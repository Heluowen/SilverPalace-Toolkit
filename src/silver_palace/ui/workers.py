"""基于 QThread 的非阻塞后台任务线程（蒙特卡洛欧非模拟、2x 长图渲染、受限 HTTP 采集）。"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Signal

from silver_palace.config_loader import ApiProfileConfig, ConfigBundle, ItemsConfig, RulesConfig
from silver_palace.gacha.collectors.base import CollectorProgress
from silver_palace.gacha.collectors.cache_extractor import extract_url_from_cache
from silver_palace.gacha.collectors.http_collector import HttpGachaCollector
from silver_palace.gacha.collectors.proxy_collector import (
    ProxySessionDiagnostics,
    SilverPalaceProxySession,
)
from silver_palace.gacha.luck_engine import DEFAULT_SIMULATIONS, LuckReport, evaluate_luck
from silver_palace.gacha.stats import AccountGachaSummary
from silver_palace.models.schema import (
    ALL_POOL_TYPES,
    DEFAULT_SERVER_TIMEZONE,
    Account,
    GachaRecord,
    GachaRecordInput,
    PoolType,
    redact_sensitive_text,
)
from silver_palace.paths import AppPaths
from silver_palace.sharing.gacha_card import render_gacha_dossier
from silver_palace.updater import (
    GITHUB_REPO,
    UpdateCheckResult,
    apply_update_result,
    check_github_updates,
)

_ORPHAN_THREADS: list[QThread] = []


def _release_orphan_thread(worker: QThread) -> None:
    try:
        _ORPHAN_THREADS.remove(worker)
    except ValueError:
        pass
    worker.deleteLater()


def safe_shutdown_qthread(worker: QThread | None, *, timeout_ms: int = 5000) -> None:
    """安全停止并回收 QThread：严禁在线程仍在运行时触发 C++ 析构（防止 SIGABRT，C3）。"""
    if worker is None:
        return
    if worker.isRunning():
        worker.requestInterruption()
        if not worker.wait(timeout_ms):
            # 线程仍阻塞于慢 I/O 时，解除窗口父子关系并托管至孤儿池待其自然退出后释放
            worker.setParent(None)
            if worker not in _ORPHAN_THREADS:
                _ORPHAN_THREADS.append(worker)
            worker.finished.connect(lambda w=worker: _release_orphan_thread(w))
            return
    worker.deleteLater()


class ProxyStopWorker(QThread):
    """后台异步停止本机定向代理并等待在途分页拉取完成（避免 UI 主线程最长冻结 37s，H17）。"""

    finished_batches = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        *,
        session: SilverPalaceProxySession,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._session = session
        self.diagnostics: ProxySessionDiagnostics | None = None

    def requestInterruption(self) -> None:  # noqa: N802
        self._session.cancel_pending_fetches()
        super().requestInterruption()

    def run(self) -> None:
        try:
            wait_fetches = not self.isInterruptionRequested()
            batches = self._session.stop(wait_for_fetches=wait_fetches)
            self.diagnostics = self._session.get_diagnostics()
        except Exception as exc:
            self.diagnostics = self._session.get_diagnostics()
            if not self.isInterruptionRequested():
                self.failed.emit(redact_sensitive_text(str(exc)))
            return
        if not self.isInterruptionRequested():
            self.finished_batches.emit(batches)


class LuckWorker(QThread):
    """后台运行固定种子蒙特卡洛欧非模拟线程。"""

    finished_report = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        *,
        account_id: int,
        records: Sequence[GachaRecord],
        rules_config: RulesConfig,
        rules_hash: str,
        simulations: int = DEFAULT_SIMULATIONS,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._account_id = account_id
        self._records = list(records)
        self._rules = rules_config
        self._rules_hash = rules_hash
        self._simulations = simulations

    def run(self) -> None:
        if self.isInterruptionRequested():
            return
        try:
            report = evaluate_luck(
                account_id=self._account_id,
                records=self._records,
                rules_config=self._rules,
                rules_hash=self._rules_hash,
                simulations=self._simulations,
            )
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(redact_sensitive_text(str(exc)))
            return
        if not self.isInterruptionRequested():
            self.finished_report.emit(report)


class DossierRenderWorker(QThread):
    """后台渲染 2x 超采样破幕侦探卷宗分享长图线程。"""

    finished_dossier = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        *,
        account: Account,
        summary: AccountGachaSummary,
        luck_report: LuckReport,
        bundle: ConfigBundle,
        paths: AppPaths,
        hide_uid: bool = True,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._account = account
        self._summary = summary
        self._luck = luck_report
        self._bundle = bundle
        self._paths = paths
        self._hide_uid = hide_uid

    def run(self) -> None:
        if self.isInterruptionRequested():
            return
        try:
            result = render_gacha_dossier(
                account=self._account,
                summary=self._summary,
                luck_report=self._luck,
                bundle=self._bundle,
                paths=self._paths,
                hide_uid=self._hide_uid,
            )
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(redact_sensitive_text(str(exc)))
            return
        if not self.isInterruptionRequested():
            self.finished_dossier.emit(result)


class HttpCollectWorker(QThread):
    """后台执行受限 HTTP 破幕拉取（仅在 api_profile.enabled=True 且用户触发时运行）。"""

    progress = Signal(object)
    finished_records = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        *,
        api_profile: ApiProfileConfig,
        auth_url: str,
        items_config: ItemsConfig | None,
        server_timezone: str = DEFAULT_SERVER_TIMEZONE,
        uid: str = "",
        region: str = "cn",
        pool_types: Sequence[PoolType] = ALL_POOL_TYPES,
        existing_remote_ids: Sequence[str] = (),
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._profile = api_profile
        self._auth_url = auth_url
        self._items_config = items_config
        self._server_timezone = server_timezone
        self._uid = uid
        self._region = region
        self._pool_types = tuple(pool_types)
        self._existing_remotes = tuple(existing_remote_ids)

    def run(self) -> None:
        if self.isInterruptionRequested():
            return
        try:
            collector = HttpGachaCollector(
                api_profile=self._profile,
                auth_url=self._auth_url,
                pool_types=self._pool_types,
                items_config=self._items_config,
                server_timezone=self._server_timezone,
                uid=self._uid,
                region=self._region,
                existing_remote_ids=self._existing_remotes,
            )
            records: list[GachaRecordInput] = collector.collect(on_progress=self._on_progress)
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(
                    redact_sensitive_text(
                        str(exc), extra_keys=self._profile.url_extraction.redact_query_keys
                    )
                )
            return
        if not self.isInterruptionRequested():
            self.finished_records.emit(records)

    def _on_progress(self, event: CollectorProgress) -> None:
        if not self.isInterruptionRequested():
            self.progress.emit(event)


class CacheSyncWorker(QThread):
    """后台一步完成「只读拷贝本地缓存提取授权 URL -> 受限白名单分页拉取」，凭据零落盘。"""

    progress = Signal(object)
    source_matched = Signal(str, str)
    finished_records = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        *,
        api_profile: ApiProfileConfig,
        game_root: Path,
        temp_root: Path,
        items_config: ItemsConfig | None,
        server_timezone: str = DEFAULT_SERVER_TIMEZONE,
        uid: str = "",
        region: str = "cn",
        pool_types: Sequence[PoolType] = ALL_POOL_TYPES,
        existing_remote_ids: Sequence[str] = (),
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._profile = api_profile
        self._game_root = game_root
        self._temp_root = temp_root
        self._items_config = items_config
        self._server_timezone = server_timezone
        self._uid = uid
        self._region = region
        self._pool_types = tuple(pool_types)
        self._existing_remotes = tuple(existing_remote_ids)

    def run(self) -> None:
        if self.isInterruptionRequested():
            return
        redact_keys = self._profile.url_extraction.redact_query_keys
        try:
            extracted = extract_url_from_cache(
                self._profile,
                game_root=self._game_root,
                temp_root=self._temp_root,
                include_heuristics=True,
            )
            if self.isInterruptionRequested():
                return
            self.source_matched.emit(extracted.source_label, extracted.redacted_url)

            collector = HttpGachaCollector(
                api_profile=self._profile,
                auth_url=extracted.auth_url,
                pool_types=self._pool_types,
                items_config=self._items_config,
                server_timezone=self._server_timezone,
                uid=self._uid,
                region=self._region,
                source="http_cache",
                existing_remote_ids=self._existing_remotes,
            )
            records: list[GachaRecordInput] = collector.collect(on_progress=self._on_progress)
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(redact_sensitive_text(str(exc), extra_keys=redact_keys))
            return
        if not self.isInterruptionRequested():
            self.finished_records.emit(records)

    def _on_progress(self, event: CollectorProgress) -> None:
        if not self.isInterruptionRequested():
            self.progress.emit(event)


class UpdateCheckWorker(QThread):
    """后台异步检查 GitHub 最新 Release 与主分支版本。"""

    finished_check = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        *,
        project_root: Path,
        repo: str = GITHUB_REPO,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._project_root = project_root
        self._repo = repo

    def run(self) -> None:
        if self.isInterruptionRequested():
            return
        try:
            result = check_github_updates(repo=self._repo, project_root=self._project_root)
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(redact_sensitive_text(str(exc)))
            return
        if not self.isInterruptionRequested():
            self.finished_check.emit(result)


class UpdateApplyWorker(QThread):
    """后台异步下载校验或快进同步 GitHub 最新版本（支持取消与实时进度）。"""

    progress = Signal(int, int)
    finished_apply = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        *,
        check_result: UpdateCheckResult,
        paths: AppPaths,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._check_result = check_result
        self._paths = paths

    def run(self) -> None:
        if self.isInterruptionRequested():
            return
        try:
            applied = apply_update_result(
                self._check_result,
                paths=self._paths,
                on_progress=self._emit_progress,
                cancel_check=self.isInterruptionRequested,
            )
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(redact_sensitive_text(str(exc)))
            return
        if not self.isInterruptionRequested():
            self.finished_apply.emit(applied)

    def _emit_progress(self, downloaded: int, total: int) -> None:
        if not self.isInterruptionRequested():
            self.progress.emit(downloaded, total)
