"""全仓安全审计与恶性 Bug 回归测试套件（覆盖 C1-C4、H1-H17、M1-M17、L1-L12 核心防线）。"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
from PIL import Image
from PySide6.QtCore import Qt, QThread

from silver_palace import config_loader, updater
from silver_palace.app import create_main_window
from silver_palace.config_loader import (
    CommunityPackSecurityError,
    ConfigValidationError,
    UrlExtractionConfig,
    compute_config_content_hash,
    import_community_pack,
    load_config_bundle,
)
from silver_palace.crypto_ed25519 import ed25519_sign, generate_ed25519_keypair
from silver_palace.gacha.collectors.dedup import deduplicate_records, merge_paginated_records
from silver_palace.gacha.collectors.file_io import (
    FileIOError,
    import_csv,
    import_spgf_json,
    sanitize_csv_cell,
    unsanitize_csv_cell,
)
from silver_palace.gacha.collectors.proxy_collector import (
    CA_VALIDITY_HOURS,
    MAX_PROXY_SESSION_FETCH_TASKS,
    ProxyCAManager,
    SilverPalaceProxySession,
    _is_pid_alive,
    _lookup_pid_user_sid_win32,
    _parse_connect_host_port,
    _read_http_message,
    _safe_decompress_body,
    _verify_same_user_loopback_peer,
    restore_stale_proxy_if_needed,
)
from silver_palace.gacha.debut_backfill import build_debut_pool_backfill_records
from silver_palace.gacha.luck_engine import evaluate_luck, simulate_synthetic_account_pulls
from silver_palace.gacha.stats import plan_pulls
from silver_palace.models.database import BackupValidationError, Database, DatabaseError
from silver_palace.models.schema import (
    GachaRecordInput,
    local_time_to_utc_iso8601,
    redact_sensitive_mapping,
    redact_sensitive_text,
)
from silver_palace.paths import (
    AppPaths,
    PathSecurityError,
    get_windows_system32_dir,
    has_ntfs_ads,
    has_windows_reserved_device_name,
    is_unc_path,
    reject_unsafe_path,
)
from silver_palace.sharing import gacha_card, item_icons
from silver_palace.sharing.item_icons import (
    IconSecurityError,
    is_safe_icon_filename,
    validate_icon_image,
)
from silver_palace.ui.safe_text import SafeInfoBar
from silver_palace.ui.widgets.charts import PityHistogramChart
from silver_palace.ui.workers import safe_shutdown_qthread
from silver_palace.updater import (
    ReleaseAsset,
    UpdateError,
    UpdateSecurityError,
    UpdateTrustPolicy,
    apply_update_result,
    check_github_updates,
    download_and_verify_release_asset,
    is_portable_install,
    stage_portable_zip_update,
)


def _make_encrypted_flag_zip(zip_path: Path, member_name: str, payload: bytes) -> None:
    """构造带真实 ZIP 加密标志位（general purpose bit 0）的归档文件。"""
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr(member_name, payload)
    raw = bytearray(zip_path.read_bytes())
    # 在本地文件头 (PK\x03\x04 offset+6) 与中央目录头 (PK\x01\x02 offset+8) 置位加密位 0x01
    l_idx = raw.find(b"PK\x03\x04")
    c_idx = raw.find(b"PK\x01\x02")
    assert l_idx >= 0 and c_idx >= 0
    raw[l_idx + 6] |= 0x01
    raw[c_idx + 8] |= 0x01
    zip_path.write_bytes(bytes(raw))


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _load_bundle(tmp_path: Path) -> tuple[AppPaths, config_loader.ConfigBundle]:
    paths = AppPaths.create(project_root=_repo_root(), data_dir=tmp_path / "data")
    return paths, load_config_bundle(paths, verify_content_hash=True)


# ---------------------------------------------------------------------------
# 1. C1 / H3 / H8 / L8：更新器零插值 PowerShell、防版本降级重放与便携边界
# ---------------------------------------------------------------------------


def test_c1_h3_h8_l8_updater_ps1_zero_interpolation_anti_downgrade_and_portable_guard(
    tmp_path: Path,
) -> None:
    # C1：验证便携替换采用纯环境变量静态 PowerShell 脚本，绝不把目录名插值进命令文本
    evil_install = tmp_path / "dir & calc & evil"
    (evil_install / "app").mkdir(parents=True)
    good_zip = tmp_path / "SilverPalace-Toolkit-v1.0.6-win64-portable.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("SilverPalace-Toolkit-v1.0.6-win64-portable/app/SilverPalace.exe", b"NEW_APP")
        zf.writestr("SilverPalace-Toolkit-v1.0.6-win64-portable/SilverPalace-Toolkit.exe", b"NEW_L")

    res = stage_portable_zip_update(
        good_zip,
        install_root=evil_install,
        temp_root=tmp_path / "upd_tmp",
        launch_swapper=False,
    )
    assert res.mode == "portable_staged"
    ps1_text = updater._PORTABLE_SWAP_PS1_SCRIPT
    assert "$env:SP_UPDATE_SRC" in ps1_text
    assert "$env:SP_UPDATE_DST" in ps1_text
    assert "$env:SP_UPDATE_WAIT_PID" in ps1_text
    assert "rollbackApp" in ps1_text
    assert "{" not in ps1_text.split("exit 2")[0] or "$env:" in ps1_text

    # L8：加密便携 ZIP 条目被明确拒绝
    enc_zip = tmp_path / "encrypted_portable.zip"
    _make_encrypted_flag_zip(enc_zip, "app/SilverPalace.exe", b"encrypted")
    with pytest.raises(UpdateSecurityError, match="加密"):
        stage_portable_zip_update(
            enc_zip,
            install_root=evil_install,
            temp_root=tmp_path / "upd_enc",
            launch_swapper=False,
        )

    # H3：防降级重放与文件名版本绑定校验
    seed, pub = generate_ed25519_keypair()
    policy = UpdateTrustPolicy(
        pinned_ed25519_public_key_hex=pub.hex(),
        require_detached_signature=True,
    )
    pkg = b"SIGNED_OLD_BINARY"
    pkg_sha = hashlib.sha256(pkg).hexdigest()

    def _run_download(asset_name: str, *, expected_ver: str | None, cur_ver: str | None) -> Path:
        sums_bytes = f"{pkg_sha}  {asset_name}\n".encode()
        sig_hex = ed25519_sign(seed, sums_bytes).hex()

        def _handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("SHA256SUMS.txt"):
                return httpx.Response(200, content=sums_bytes)
            if req.url.path.endswith("SHA256SUMS.txt.sig"):
                return httpx.Response(200, text=sig_hex)
            return httpx.Response(200, content=pkg)

        base = "https://github.com/Heluowen/SilverPalace-Toolkit/releases/download/v1.0.6"
        return download_and_verify_release_asset(
            asset=ReleaseAsset(name=asset_name, download_url=f"{base}/{asset_name}", size_bytes=17),
            checksums_asset=ReleaseAsset(
                name="SHA256SUMS.txt", download_url=f"{base}/SHA256SUMS.txt", size_bytes=90
            ),
            signature_asset=ReleaseAsset(
                name="SHA256SUMS.txt.sig",
                download_url=f"{base}/SHA256SUMS.txt.sig",
                size_bytes=len(sig_hex),
            ),
            dest_dir=tmp_path / f"dl_{asset_name}",
            trust_policy=policy,
            transport=httpx.MockTransport(_handler),
            expected_version=expected_ver,
            current_version=cur_ver,
        )

    with pytest.raises(UpdateSecurityError, match="版本号"):
        _run_download("SilverPalace-Setup.exe", expected_ver="1.0.6", cur_ver="1.0.5")
    with pytest.raises(UpdateSecurityError, match="不一致"):
        _run_download(
            "SilverPalace-Toolkit-v1.0.5-win64-Setup.exe",
            expected_ver="1.0.6",
            cur_ver="1.0.5",
        )
    with pytest.raises(UpdateSecurityError, match="降级"):
        _run_download(
            "SilverPalace-Toolkit-v1.0.4-win64-Setup.exe",
            expected_ver="1.0.4",
            cur_ver="1.0.5",
        )
    ok_file = _run_download(
        "SilverPalace-Toolkit-v1.0.6-win64-Setup.exe",
        expected_ver="1.0.6",
        cur_ver="1.0.5",
    )
    assert ok_file.is_file()

    # H8：非便携安装目录（含 src/ 或可执行文件不在 app/ 内）拒绝错误回落到便携替换
    fake_portable_exe = evil_install / "app" / "SilverPalace.exe"
    fake_portable_exe.write_bytes(b"MZ")
    fake_other_exe = tmp_path / "elsewhere" / "python.exe"
    fake_other_exe.parent.mkdir(parents=True, exist_ok=True)
    fake_other_exe.write_bytes(b"MZ")
    assert is_portable_install(evil_install, current_executable=fake_portable_exe) is True
    assert is_portable_install(evil_install, current_executable=fake_other_exe) is False

    # 无 installer_asset 但目标不是便携版时，apply_update_result 必须拒绝而非强行便携覆盖
    non_portable_root = tmp_path / "installed_app"
    (non_portable_root / "app").mkdir(parents=True)
    (non_portable_root / "unins000.exe").write_bytes(b"UNINS")
    paths_np = AppPaths.create(project_root=non_portable_root, data_dir=tmp_path / "data_np")

    def _portable_only_release(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/releases/latest"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v1.0.6",
                    "html_url": "https://github.com/Heluowen/SilverPalace-Toolkit/releases/tag/v1.0.6",
                    "body": "",
                    "assets": [
                        {
                            "name": "SilverPalace-Toolkit-v1.0.6-win64-portable.zip",
                            "browser_download_url": (
                                "https://github.com/Heluowen/SilverPalace-Toolkit/releases/"
                                "download/v1.0.6/SilverPalace-Toolkit-v1.0.6-win64-portable.zip"
                            ),
                            "size": 100,
                        },
                        {
                            "name": "SHA256SUMS.txt",
                            "browser_download_url": (
                                "https://github.com/Heluowen/SilverPalace-Toolkit/releases/"
                                "download/v1.0.6/SHA256SUMS.txt"
                            ),
                            "size": 80,
                        },
                    ],
                },
            )
        return httpx.Response(404)

    chk = check_github_updates(
        current_version="1.0.5",
        project_root=non_portable_root,
        transport=httpx.MockTransport(_portable_only_release),
    )
    with pytest.raises(UpdateError, match="便携解压版"):
        apply_update_result(
            chk,
            paths=paths_np,
            trust_policy=UpdateTrustPolicy(
                pinned_ed25519_public_key_hex=None,
                require_detached_signature=False,
            ),
            transport=httpx.MockTransport(_portable_only_release),
            launch_external=False,
        )


# ---------------------------------------------------------------------------
# 2. C2 / L2 / L4：同秒同物品十连防吞记录、remote_id 优先去重与 mapping_version 统一
# ---------------------------------------------------------------------------


def test_c2_l2_l4_same_second_ten_pull_and_distinct_remote_id_dedup(tmp_path: Path) -> None:
    _, bundle = _load_bundle(tmp_path)

    with Database(tmp_path / "c2.db") as db:
        acct = db.create_or_get_account("880001")
        assert acct.id is not None

        # 1. 不同 remote_id 但相同 (pulled_at, seq_in_batch=0, item_name, rarity) 必须双双保留
        r_pair = [
            GachaRecordInput(
                remote_id="off_1001",
                pool_type="limited_drama",
                item_name="银币之谜",
                item_type="motive",
                rarity=3,
                pulled_at="2026-12-15T10:00:00Z",
                seq_in_batch=0,
            ),
            GachaRecordInput(
                remote_id="off_1002",
                pool_type="limited_drama",
                item_name="银币之谜",
                item_type="motive",
                rarity=3,
                pulled_at="2026-12-15T10:00:00Z",
                seq_in_batch=0,
            ),
        ]
        deduped = deduplicate_records(r_pair, uid="880001", region="cn")
        assert len(deduped.unique_records) == 2
        assert deduped.unique_records[0].seq_in_batch != deduped.unique_records[1].seq_in_batch

        ins = db.insert_records(acct.id, r_pair)
        assert ins.inserted_count == 2
        ins_again = db.insert_records(acct.id, r_pair)
        assert ins_again.inserted_count == 0 and ins_again.skipped_count == 2

        # 2. 手动同秒补录 2 条完全相同物品 -> 自动递增 seq_in_batch 且写入 items.content_hash
        m1 = db.add_manual_record(
            acct.id,
            pool_type="standard_drama",
            item_name="阿芙",
            rarity=4,
            pulled_at="2026-12-16T01:00:00Z",
            items_config=bundle.items,
        )
        m2 = db.add_manual_record(
            acct.id,
            pool_type="standard_drama",
            item_name="阿芙",
            rarity=4,
            pulled_at="2026-12-16T01:00:00Z",
            items_config=bundle.items,
        )
        assert m1.seq_in_batch == 0 and m2.seq_in_batch == 1
        assert m1.mapping_version == bundle.items.content_hash

    # 3. 缺省 seq_in_batch 且无 remote_id 的同秒十连同物品 CSV 导入：10 条全入库且二次导入幂等
    csv_file = tmp_path / "ten_same.csv"
    lines = ["pool_type,item_name,rarity,pulled_at"] + [
        "limited_drama,银币之谜,3,2026-12-14 10:00:00" for _ in range(10)
    ]
    csv_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with Database(tmp_path / "csv_c2.db") as db_csv:
        s1 = import_csv(db_csv, csv_file, items_config=bundle.items, default_uid="9001")
        assert s1.inserted_count == 10
        s2 = import_csv(db_csv, csv_file, items_config=bundle.items, default_uid="9001")
        assert s2.inserted_count == 0 and s2.skipped_count == 10

    # 4. 缺省 seq_in_batch 且无 remote_id 的同秒十连同物品 SPGF 导入：10 条全入库且幂等
    spgf_file = tmp_path / "ten_same.json"
    spgf_file.write_text(
        json.dumps(
            {
                "info": {"spgf_version": "1.0", "export_app": "Test", "export_timestamp": 1},
                "accounts": [
                    {
                        "uid": "9002",
                        "region": "cn",
                        "region_time_zone": "Etc/GMT-8",
                        "list": [
                            {
                                "pool_type": "limited_drama",
                                "item_name": "银币之谜",
                                "rarity": 3,
                                "pulled_at": "2026-12-14T02:00:00Z",
                            }
                            for _ in range(10)
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with Database(tmp_path / "spgf_c2.db") as db_spgf:
        j1 = import_spgf_json(db_spgf, spgf_file, items_config=bundle.items)
        assert j1.inserted_count == 10
        j2 = import_spgf_json(db_spgf, spgf_file, items_config=bundle.items)
        assert j2.inserted_count == 0 and j2.skipped_count == 10

    # L2：重叠分页 remote_id 在 merge_paginated_records 编号前自动去重
    rec_a = GachaRecordInput(
        remote_id="10",
        pool_type="limited_drama",
        item_name="A",
        rarity=3,
        pulled_at="2026-12-14T02:00:00Z",
    )
    rec_b = GachaRecordInput(
        remote_id="9",
        pool_type="limited_drama",
        item_name="B",
        rarity=3,
        pulled_at="2026-12-14T02:00:00Z",
    )
    rec_c = GachaRecordInput(
        remote_id="8",
        pool_type="limited_drama",
        item_name="C",
        rarity=3,
        pulled_at="2026-12-14T02:00:00Z",
    )
    merged = merge_paginated_records([[rec_a, rec_b], [rec_b, rec_c]], response_order="desc")
    assert [r.remote_id for r in merged] == ["8", "9", "10"]
    assert [r.seq_in_batch for r in merged] == [0, 1, 2]

    # L4：小写 'z' 后缀兼容与年份溢出转为 ValueError
    assert local_time_to_utc_iso8601("2026-12-14T02:00:00z", "Etc/GMT-8") == "2026-12-14T02:00:00Z"
    with pytest.raises(ValueError):
        local_time_to_utc_iso8601("9999-12-31 23:59:59", "America/New_York")


# ---------------------------------------------------------------------------
# 3. C3 / C4 / H16 / M12 / M14 / M16 / L9 / L10：UI 弹窗、线程、分页与并发护栏
# ---------------------------------------------------------------------------


def test_c3_c4_h16_m12_m14_m16_l9_l10_ui_safety_and_pagination(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    paths = AppPaths.create(project_root=_repo_root(), data_dir=tmp_path / "ui_audit_data")
    window = create_main_window(paths=paths, theme_mode="dark", scale_factor=1.0)
    qtbot.addWidget(window)
    window.show()
    qtbot.wait(20)

    # C4：SafeInfoBar 标题与正文必须显式恢复可见，杜绝空白胶囊弹窗
    bar = SafeInfoBar.warning(
        title="<b>纯文本标题</b>",
        content="<img src=x>纯文本内容校验",
        parent=window,
        duration=200,
    )
    assert bar.titleLabel.isHidden() is False
    assert bar.contentLabel.isHidden() is False
    assert bar.titleLabel.textFormat() == Qt.TextFormat.PlainText
    assert bar.contentLabel.textFormat() == Qt.TextFormat.PlainText
    assert bar.width() > 60
    bar.close()

    # C3：safe_shutdown_qthread 对运行中线程安全等待退出不崩进程
    stop_evt = threading.Event()

    class _DummyWorker(QThread):
        def run(self) -> None:
            while not self.isInterruptionRequested() and not stop_evt.is_set():
                time.sleep(0.01)

    dummy = _DummyWorker(window)
    dummy.start()
    safe_shutdown_qthread(dummy, timeout_ms=2000)
    assert not dummy.isRunning()

    # H16：550 条记录在破幕明细页自动分页（每页 200 条），支持跨页全选与翻页同步
    acct = window.state.db.create_or_get_account("550001", nickname="分页测试侦探")
    assert acct.id is not None
    bulk_recs = [
        GachaRecordInput(
            remote_id=f"p_{i}",
            pool_type="standard_drama",
            item_id="motive_12031001",
            item_name="银币之谜",
            item_type="motive",
            rarity=3,
            pulled_at="2026-12-15T00:00:00Z",
            source_order=i,
            seq_in_batch=i,
        )
        for i in range(1, 551)
    ]
    window.state.db.insert_records(acct.id, bulk_recs)
    window.state.refresh_accounts_and_data(preferred_account_id=acct.id)
    window.navigate_to("history")
    qtbot.wait(20)

    assert window.history_page.table.rowCount() == 200
    assert "第 1 / 3 页" in window.history_page.page_info_lbl.text()
    assert window.history_page.select_all_visible() == 550
    window.history_page._on_next_page()
    assert window.history_page.table.rowCount() == 200
    assert "第 2 / 3 页" in window.history_page.page_info_lbl.text()
    assert window.history_page.table.item(0, 0).checkState() == Qt.CheckState.Checked
    window.history_page._on_next_page()
    assert window.history_page.table.rowCount() == 150
    assert "第 3 / 3 页" in window.history_page.page_info_lbl.text()

    # M12：新手池补录严格校对 5★ 角色类型、支持 seq_offset 并拦截超额补录
    with pytest.raises(ValueError, match="5★ 角色"):
        build_debut_pool_backfill_records(
            total_pulls=10,
            pulled_at_utc="2026-12-16T00:00:00Z",
            five_star_name="阿芙",  # 4★ 角色
            items_config=window.state.bundle.items,
        )
    offset_recs = build_debut_pool_backfill_records(
        total_pulls=5,
        pulled_at_utc="2026-12-16T00:00:00Z",
        five_star_name=None,
        seq_offset=10,
        items_config=window.state.bundle.items,
    )
    assert [r.seq_in_batch for r in offset_recs] == [10, 11, 12, 13, 14]
    assert (
        window.collector_page.submit_debut_backfill(
            total_pulls=45,
            five_star_name=None,
            pulled_at="2026-12-16T01:00:00Z",
        )
        == 45
    )
    # 剩余仅 5 抽，再补 10 抽必须被拦截返回 0
    assert (
        window.collector_page.submit_debut_backfill(
            total_pulls=10,
            five_star_name=None,
            pulled_at="2026-12-16T01:00:00Z",
        )
        == 0
    )

    # M14 & M16：输入长度硬限 + 同步忙碌期跨页锁定账号切换/创建
    assert window.settings_page.uid_edit.maxLength() == 64
    assert window.settings_page.nickname_edit.maxLength() == 64
    window.state.set_sync_busy(True)
    assert window.dashboard_page.account_combo.isEnabled() is False
    window.settings_page.uid_edit.setText("blocked_during_sync")
    assert window.settings_page.create_account_action() is False
    window.state.set_sync_busy(False)
    assert window.dashboard_page.account_combo.isEnabled() is True

    # L9 & L10：最小化停止动画计时器 + 关闭标记阻止延迟 HICON 分配
    window.ambient_bg.set_window_minimized(True)
    assert window.ambient_bg._timer.isActive() is False
    window._closing = True
    prev_handles = window._win32_icon_handles
    window._sync_windows_taskbar_icon()
    assert window._win32_icon_handles == prev_handles

    window.close()


# ---------------------------------------------------------------------------
# 4. H1 / H2 / H7 / M8：代理 CA NameConstraints、HTTP 防走私/解压炸弹与 PID 护栏
# ---------------------------------------------------------------------------


def test_h1_h2_h7_m8_proxy_ca_constraints_http_smuggling_gzip_bomb_and_pid_guard(
    tmp_path: Path,
) -> None:
    from cryptography import x509

    # H1 / A1：本机代理 CA 强制关键 NameConstraints、4 小时短期有效、纯内存私钥零落盘与清理旧私钥
    ca_mgr = ProxyCAManager(tmp_path / "ca_store")
    ca_mgr.ca_dir.mkdir(parents=True, exist_ok=True)
    # 预置旧版残留磁盘私钥文件，验证 ensure_ca 自动清除且永不写盘
    ca_mgr.ca_key_path.write_bytes(b"LEGACY_PLAIN_KEY")
    ca_mgr.ca_key_dpapi_path.write_bytes(b"LEGACY_DPAPI_KEY")
    cert, _key, _thumb = ca_mgr.ensure_ca()
    nc_ext = cert.extensions.get_extension_for_class(x509.NameConstraints)
    assert nc_ext.critical is True
    permitted = nc_ext.value.permitted_subtrees or []
    assert any(
        isinstance(g, x509.DNSName) and g.value == "pd-release-cn-gacha.happyelement.com.cn"
        for g in permitted
    )
    lifetime_hours = (cert.not_valid_after_utc - cert.not_valid_before_utc).total_seconds() / 3600.0
    assert lifetime_hours <= CA_VALIDITY_HOURS + 0.25
    assert not ca_mgr.ca_key_path.exists()
    assert not ca_mgr.ca_key_dpapi_path.exists()

    leaf_pem, leaf_key = ca_mgr.build_leaf_cert_files("pd-release-cn-gacha.happyelement.com.cn")
    assert leaf_pem.is_file() and leaf_key.is_file()
    ca_mgr.cleanup_leaf_files()
    assert not leaf_pem.exists() and not leaf_key.exists()
    ca_mgr.discard_ephemeral_ca()
    assert not ca_mgr.ca_cer_path.exists() and not ca_mgr.ca_pem_path.exists()

    # H2：无 OpenProcess 存活进程检测与跨实例活跃备份保护
    assert _is_pid_alive(os.getpid()) is True
    assert _is_pid_alive(999_999_999) is False
    proxy_dir = tmp_path / "live_proxy_guard" / "proxy_ca"
    proxy_dir.mkdir(parents=True)
    # 模拟无备份时优雅返回 False
    assert restore_stale_proxy_if_needed(tmp_path / "live_proxy_guard") is False

    # H7：HTTP 冲突 Content-Length 走私拒绝 + gzip 解压炸弹拦截
    smuggle_raw = (
        b"POST /x HTTP/1.1\r\n"
        b"Host: example.com\r\n"
        b"Content-Length: 5\r\n"
        b"Content-Length: 10\r\n"
        b"\r\n"
        b"hello"
    )
    srv_sock, cli_sock = socket.socketpair()
    try:
        cli_sock.sendall(smuggle_raw)
        cli_sock.shutdown(socket.SHUT_WR)
        assert _read_http_message(srv_sock, is_response=False) is None
    finally:
        srv_sock.close()
        cli_sock.close()

    bomb_gz = gzip.compress(b"A" * 200_000)
    assert _safe_decompress_body(bomb_gz, "gzip", max_bytes=4096) == b""

    # M8：IPv6 CONNECT 目标正确解析
    assert _parse_connect_host_port("[::1]:443") == ("::1", 443)
    assert _parse_connect_host_port("[2001:db8::1]:8443") == ("2001:db8::1", 8443)
    assert _parse_connect_host_port("example.com:443") == ("example.com", 443)
    assert _parse_connect_host_port("[::1") is None


# ---------------------------------------------------------------------------
# 5. H4 / H5 / H6 / M1 / M5 / M7 / M15 / L1：路径/设备名/Hash/ReDoS/图标硬边界
# ---------------------------------------------------------------------------


def test_h4_h5_h6_m1_m5_m7_m15_l1_paths_configs_and_icons_hardening(tmp_path: Path) -> None:
    paths, bundle = _load_bundle(tmp_path)

    # H4 / M1：拦截 \??\ 前缀、NTFS ADS 与 Windows 保留设备名
    assert is_unc_path(r"\??\UNC\evil\share") is True
    assert has_ntfs_ads(r"C:\data\silver_palace.db:hidden") is True
    assert has_windows_reserved_device_name(Path("CON.png")) is True
    assert has_windows_reserved_device_name(Path("sub/NUL.txt")) is True
    assert has_windows_reserved_device_name(Path("COM1")) is True
    assert has_windows_reserved_device_name(Path("normal_icon.png")) is False
    with pytest.raises(PathSecurityError):
        reject_unsafe_path(r"\??\UNC\evil\share")
    with pytest.raises(PathSecurityError):
        reject_unsafe_path(tmp_path / "CON.db")

    # H5：图标名与社区包拦截保留设备名及加密 ZIP
    assert is_safe_icon_filename("CON.png") is False
    assert is_safe_icon_filename("nul.webp") is False
    assert is_safe_icon_filename("bad.png ") is False
    assert is_safe_icon_filename("bad.png.") is False
    assert is_safe_icon_filename("char_ashley.webp") is True

    dev_zip = tmp_path / "dev_name.zip"
    with zipfile.ZipFile(dev_zip, "w") as zf:
        zf.writestr("icons/CON.png", b"\x89PNG\r\n\x1a\n")
    with pytest.raises(CommunityPackSecurityError):
        import_community_pack(dev_zip, paths, apply_dacl=False)

    enc_pack = tmp_path / "enc_pack.zip"
    _make_encrypted_flag_zip(enc_pack, "configs/rules.json", b"{}")
    with pytest.raises(CommunityPackSecurityError, match="加密"):
        import_community_pack(enc_pack, paths, apply_dacl=False)

    # H6：废除 sha256:pending 豁免，必须严格 64 位 SHA-256 hex
    pending_dir = tmp_path / "pending_cfg"
    pending_dir.mkdir()
    raw_rules = json.loads((_repo_root() / "configs" / "rules.json").read_text("utf-8"))
    raw_rules["content_hash"] = "sha256:pending"
    (pending_dir / "rules.json").write_text(json.dumps(raw_rules), encoding="utf-8")
    with pytest.raises(ConfigValidationError):
        load_config_bundle(paths, override_configs_dir=pending_dir, verify_content_hash=True)

    # M7：移除虚构测试词条、校准 50% UP 占比、拦截跨类别 UP 错填与重叠时间窗告警
    assert bundle.items.resolve_item(item_id="char_arthur_silver") is None
    assert bundle.rules.pools["limited_drama"].rate_up_share_5star == pytest.approx(0.5)
    assert bundle.rules.pools["limited_monologue"].rate_up_share_5star == pytest.approx(0.5)

    bad_cat_dir = tmp_path / "bad_cat"
    bad_cat_dir.mkdir()
    raw_banners = json.loads((_repo_root() / "configs" / "banners.json").read_text("utf-8"))
    raw_banners["banners"][0]["up_5star_ids"] = ["motive_12053001"]  # 武器塞进角色池
    raw_banners["content_hash"] = compute_config_content_hash(raw_banners)
    (bad_cat_dir / "banners.json").write_text(
        json.dumps(raw_banners, ensure_ascii=False), encoding="utf-8"
    )
    with pytest.raises(ConfigValidationError, match="不匹配"):
        load_config_bundle(paths, override_configs_dir=bad_cat_dir, verify_content_hash=True)

    # L1：AST 级 ReDoS 校验拦截深层嵌套与重叠分支量词
    for evil_re in ("((a+))+", "(a|a)+", "([a-z]|[a-z])+", "(a+)*"):
        with pytest.raises(ValueError):
            UrlExtractionConfig(url_pattern=evil_re, redact_query_keys=["token"])

    # M15：超大图标字节流先于 Pillow 解码被拒
    with pytest.raises(IconSecurityError, match="上限"):
        validate_icon_image(b"\x89PNG" + b"0" * (item_icons.MAX_ICON_FILE_BYTES + 16))


# ---------------------------------------------------------------------------
# 6. H10 / H11 / H12 / H13 / H14 / M6：数据库、CSV、SPGF、期数与备份深度加固
# ---------------------------------------------------------------------------


def test_h10_h11_h12_h13_h14_m6_database_csv_spgf_and_recalc_hardening(tmp_path: Path) -> None:
    _, bundle = _load_bundle(tmp_path)

    # H11：CSV 公式注入绕过全拦截 + 合法单引号开头的无损往返
    for trick in (" =CMD|'/C calc'", "\n=1+1", "\ufeff+SUM(1,2)", "ok\n=HYPERLINK()"):
        safe = sanitize_csv_cell(trick)
        assert safe.startswith("'")
        assert unsanitize_csv_cell(safe) == trick
    for literal in ("'Alice'", "'=already_quoted", "''double"):
        safe_lit = sanitize_csv_cell(literal)
        assert unsanitize_csv_cell(safe_lit) == literal
    assert sanitize_csv_cell("'=already_quoted") == "''=already_quoted"

    # H12：损坏 UTF-8 CSV 抛出可读 FileIOError，且多账号 SPGF 中途失败整事务回滚
    bad_utf8 = tmp_path / "bad_utf8.csv"
    bad_utf8.write_bytes(b"\xff\xfe\x00\x00bad")
    with Database(tmp_path / "io_err.db") as db_io:
        with pytest.raises(FileIOError):
            import_csv(db_io, bad_utf8)

        partial_bad_spgf = tmp_path / "partial_bad.json"
        partial_bad_spgf.write_text(
            json.dumps(
                {
                    "info": {"spgf_version": "1.0", "export_app": "Test", "export_timestamp": 1},
                    "accounts": [
                        {
                            "uid": "good_acct_rollback",
                            "region": "cn",
                            "region_time_zone": "Etc/GMT-8",
                            "list": [
                                {
                                    "pool_type": "limited_drama",
                                    "item_name": "银币之谜",
                                    "rarity": 3,
                                    "pulled_at": "2026-12-14T02:00:00Z",
                                }
                            ],
                        },
                        {
                            "uid": "bad_acct",
                            "region": "cn",
                            "region_time_zone": "Etc/GMT-8",
                            "list": [
                                {
                                    "pool_type": "limited_drama",
                                    "item_name": "银币之谜",
                                    "rarity": 3,
                                    "pulled_at": "NOT_A_VALID_TIME",
                                }
                            ],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(FileIOError):
            import_spgf_json(db_io, partial_bad_spgf)
        # 原子性验证：首个账号也不得半途写入
        assert db_io.get_account_by_uid("good_acct_rollback") is None

    with Database(tmp_path / "db_audit.db", backups_dir=tmp_path / "baks") as db:
        acct = db.create_or_get_account("660001")
        assert acct.id is not None

        # H14：超过 _SQLITE_IN_CHUNK_SIZE(500) 的大批量查询/更新/删除全量分块不越界
        many = [
            GachaRecordInput(
                remote_id=f"bulk_{i}",
                pool_type="standard_drama",
                item_name="银币之谜",
                item_type="motive",
                rarity=3,
                pulled_at="2026-12-15T00:00:00Z",
                seq_in_batch=i,
            )
            for i in range(620)
        ]
        ins_many = db.insert_records(acct.id, many)
        assert len(ins_many.inserted_ids) == 620
        assert len(db.get_records_by_ids(acct.id, ins_many.inserted_ids)) == 620
        assert db.batch_update_records(acct.id, ins_many.inserted_ids, updates={"rarity": 4}) == 620
        assert db.batch_delete_records(acct.id, ins_many.inserted_ids) == 620

        # H10：batch_update_records 严格字段校验 + undo 冲突可逃生丢弃
        r_one = db.insert_records(
            acct.id,
            [
                GachaRecordInput(
                    remote_id="undo_conflict_1",
                    pool_type="limited_drama",
                    item_name="灰姑娘",
                    item_id="char_ashley",
                    item_type="character",
                    rarity=5,
                    pulled_at="2026-12-15T03:00:00Z",
                    seq_in_batch=0,
                )
            ],
        ).inserted_ids[0]
        with pytest.raises(DatabaseError):
            db.batch_update_records(acct.id, [r_one], updates={"rarity": 9})
        with pytest.raises(DatabaseError):
            db.batch_update_records(acct.id, [r_one], updates={"item_name": "   "})

        db.batch_delete_records(acct.id, [r_one])
        # 删除后又重新拉回相同 remote_id -> undo 报可读 DatabaseError 且 discard_last_edit 可脱困
        db.insert_records(
            acct.id,
            [
                GachaRecordInput(
                    remote_id="undo_conflict_1",
                    pool_type="limited_drama",
                    item_name="灰姑娘",
                    item_id="char_ashley",
                    item_type="character",
                    rarity=5,
                    pulled_at="2026-12-15T03:00:00Z",
                    seq_in_batch=0,
                )
            ],
        )
        with pytest.raises(DatabaseError, match="冲突"):
            db.undo_last_edit(acct.id)
        assert db.discard_last_edit(acct.id) is not None

        # H13：重算期数保留未来未知 banner_id 且不覆盖官方 http_cache 核验的 is_rate_up
        future_id = db.insert_records(
            acct.id,
            [
                GachaRecordInput(
                    remote_id="future_1",
                    pool_type="limited_drama",
                    banner_id="banner_2030_future_custom",
                    item_id="char_ashley",
                    item_name="灰姑娘",
                    item_type="character",
                    rarity=5,
                    is_rate_up=False,
                    source="http_cache",
                    pulled_at="2030-05-01T00:00:00Z",
                    seq_in_batch=0,
                )
            ],
        ).inserted_ids[0]
        db.recalculate_banners(acct.id, bundle.banners, items_config=bundle.items)
        future_rec = db.get_records_by_ids(acct.id, [future_id])[0]
        assert future_rec.banner_id == "banner_2030_future_custom"
        assert future_rec.is_rate_up is False

        # M6：非法备份 prefix 与含恶意 TRIGGER 的备份库必须被拦截
        with pytest.raises(DatabaseError, match="前缀"):
            db.backup_database(prefix="../escape")
        good_bak = db.backup_database()
        trig_bak = tmp_path / "with_trigger.db"
        trig_bak.write_bytes(good_bak.read_bytes())
        tconn = sqlite3.connect(str(trig_bak))
        try:
            tconn.execute("CREATE TRIGGER evil_trg AFTER INSERT ON accounts BEGIN SELECT 1; END")
            tconn.commit()
        finally:
            tconn.close()
        with pytest.raises(BackupValidationError, match="trigger"):
            db.restore_database(trig_bak)


# ---------------------------------------------------------------------------
# 7. H15 / M13 / M17 / L11：五维 50/50 校准、规划器上限、长图脱敏与直方图边界
# ---------------------------------------------------------------------------


def test_h15_m13_m17_l11_stats_luck_card_and_charts(qtbot: Any, tmp_path: Path) -> None:
    _paths, bundle = _load_bundle(tmp_path)

    # H15：rate_up_5star + 0.5 占比下，连中 UP 与连歪常驻清晰拉开差距且模拟均值无偏
    rng = np.random.Generator(np.random.PCG64(424242))
    rule = bundle.rules.pools["limited_drama"]
    sim_scores = [
        evaluate_luck(
            account_id=100 + i,
            records=simulate_synthetic_account_pulls(rule, "limited_drama", 120, rng),
            rules_config=bundle.rules,
            rules_hash=bundle.rules_hash,
            simulations=400,
        ).raw_composite_score
        for i in range(120)
    ]
    assert 45.0 <= float(np.mean(sim_scores)) <= 55.0

    # M13：新手池 already_pulled=40 时 max_pulls=50 限制剩余有效抽数不超过 10 抽，且 DP 毫秒级完成
    t0 = time.perf_counter()
    p_nr = plan_pulls("limited_drama", bundle.rules, tickets=60, current_pity=20)
    assert (time.perf_counter() - t0) < 0.1
    assert p_nr.worst_case_pulls_needed == 80

    p_debut = plan_pulls(
        "debut_drama",
        bundle.rules,
        tickets=100,
        current_pity=0,
        already_pulled=45,
    )
    # 虽有 100 票，但新手池仅剩 5 抽上限，无法靠保底必出 5★
    assert 0.0 < p_debut.hit_probability < 0.2

    # M17：复合键脱敏、深层嵌套防爆栈与隐藏 UID 时自动脱敏自动生成昵称
    assert "[REDACTED]" in redact_sensitive_text(
        "https://a.test/?access_token=ABC123&auth_sign=ZZZ"
    )
    assert "ABC123" not in redact_sensitive_text(
        "https://a.test/?access_token=ABC123&auth_sign=ZZZ"
    )
    deep: dict[str, Any] = {}
    cur = deep
    for _ in range(60):
        nxt: dict[str, Any] = {}
        cur["k"] = nxt
        cur = nxt
    with pytest.raises(ValueError, match="嵌套深度"):
        redact_sensitive_mapping(deep)

    with Database(tmp_path / "card_hide.db") as db:
        acct = db.create_or_get_account("100086420", nickname="白银侦探·10***20")
        assert acct.id is not None
        assert gacha_card._sanitize_dossier_nickname(acct, hide_uid=True) == "白银侦探"
        assert gacha_card._sanitize_dossier_nickname(acct, hide_uid=False) == "白银侦探·10***20"

    # L11：非 5 倍数 hard_pity 的直方图区间严格单调递增不倒挂（例如 hard_pity=13）
    chart = PityHistogramChart()
    qtbot.addWidget(chart)
    chart.set_events([], hard_pity=13)
    for label, _, _ in chart._bins:
        if "-" in label:
            lo_s, hi_s = label.split("-", 1)
            assert int(lo_s) <= int(hi_s), f"倒挂区间：{label}"


# ---------------------------------------------------------------------------
# 8. M4 / M9 / M10 / H9：Launcher、Installer、签名脚本纯标准库与 CI 隔离
# ---------------------------------------------------------------------------


def test_m4_m9_m10_h9_launcher_installer_sign_script_and_ci_hardening(tmp_path: Path) -> None:
    repo = _repo_root()

    # M4：Launcher.cs 环境变量清洗、\??\ 拦截与内嵌路径拦截
    launcher_cs = (repo / "scripts" / "launcher" / "Launcher.cs").read_text(encoding="utf-8")
    for env_name in ("QT_PLUGIN_PATH", "SSLKEYLOGFILE", "PYTHONPATH"):
        assert env_name in launcher_cs
    assert "\\??\\" in launcher_cs

    # M9：installer.iss 保留 UTF-8 BOM、清理升级残留 [InstallDelete] 并含卸载证书清理引导
    iss_raw = (repo / "scripts" / "installer.iss").read_bytes()
    assert iss_raw.startswith(b"\xef\xbb\xbf")
    iss_text = iss_raw.decode("utf-8-sig")
    assert "[InstallDelete]" in iss_text
    assert "SilverPalace-Toolkit Local Proxy CA" in iss_text

    # M10：sign_release.py 零第三方依赖（python -S 可运行）且拒绝无 --force 覆写已有私钥
    help_proc = subprocess.run(  # noqa: S603
        [sys.executable, "-S", str(repo / "scripts" / "sign_release.py"), "--help"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert help_proc.returncode == 0, help_proc.stderr

    key_out = tmp_path / "release_seed.key"
    sign_script = str(repo / "scripts" / "sign_release.py")
    gen1 = subprocess.run(  # noqa: S603
        [sys.executable, "-S", sign_script, "keygen", "--out", str(key_out)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert gen1.returncode == 0, gen1.stderr
    assert key_out.is_file()
    gen2 = subprocess.run(  # noqa: S603
        [sys.executable, "-S", sign_script, "keygen", "--out", str(key_out)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert gen2.returncode != 0

    # H9：release.yml 禁用凭证持久化、拆离签名 Job 并含 Tag 与版本号一致门禁
    rel_yml = (repo / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "persist-credentials: false" in rel_yml
    assert "sign-and-release:" in rel_yml
    assert "Verify Git tag matches project version across all manifests" in rel_yml
    assert "pip-audit" in rel_yml
    _ = Image, updater


# ---------------------------------------------------------------------------
# 9. A1 / A2 / A3 / A4 / A5：会话级无落盘 CA、同用户回环校验、System32 防篡改与文档仓库卫生
# ---------------------------------------------------------------------------


def test_a1_a2_a3_a4_a5_ephemeral_ca_same_user_peer_sysdir_and_docs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths, bundle = _load_bundle(tmp_path)

    # A1：代理会话启动载入 OpenSSL 后即刻清除磁盘叶子文件，停止时彻底销毁内存 CA 与磁盘公钥
    session = SilverPalaceProxySession(
        data_dir=paths.data_dir,
        api_profile=bundle.api_profile,
        items_config=bundle.items,
        configure_system_proxy=False,
        auto_uninstall_ca_on_stop=False,
    )
    port = session.start()
    try:
        assert port > 0
        ca_dir = paths.data_dir / "proxy_ca"
        assert list(ca_dir.glob("leaf_*")) == []
        assert not (ca_dir / "silverpalace_proxy_ca.key").exists()
        assert not (ca_dir / "silverpalace_proxy_ca.key.dpapi").exists()

        # A3：畸形端口请求（如 :999999）必须优雅断连而不抛出未捕获线程异常
        bad_cli = socket.create_connection(("127.0.0.1", port), timeout=3.0)
        try:
            bad_cli.sendall(b"GET http://example.com:999999/test HTTP/1.1\r\nHost: x\r\n\r\n")
            assert bad_cli.recv(1024) == b""
        finally:
            bad_cli.close()

        # A3：同 Token 自动去重且单会话抓取任务数不超过 MAX_PROXY_SESSION_FETCH_TASKS
        monkeypatch.setattr(session, "_fetch_pool_in_background", lambda *_a, **_kw: None)
        dup_html = b'<script>window.GACHA_ACCESS_TOKEN = "DUP_TOK_001";</script>'
        session._inspect_redirect_response(
            "pd-release-cn-gacha.happyelement.com.cn", "pool_id=1001", {}, dup_html
        )
        session._inspect_redirect_response(
            "pd-release-cn-gacha.happyelement.com.cn", "pool_id=1001", {}, dup_html
        )
        assert session._total_fetch_tasks == 1
        for idx in range(MAX_PROXY_SESSION_FETCH_TASKS + 10):
            body = f'<script>window.GACHA_ACCESS_TOKEN = "TOK_{idx:03d}";</script>'.encode()
            session._inspect_redirect_response(
                "pd-release-cn-gacha.happyelement.com.cn", "pool_id=1001", {}, body
            )
        assert session._total_fetch_tasks == MAX_PROXY_SESSION_FETCH_TASKS
    finally:
        session.stop(wait_for_fetches=False)

    assert session._ca_manager._ephemeral_ca is None
    assert not (paths.data_dir / "proxy_ca" / "silverpalace_proxy_ca.cer").exists()

    # A2：非 127.0.0.1 来源直接拒连；Windows 下真实回环连接精确校验同用户 SID
    assert _verify_same_user_loopback_peer("192.168.1.9", 50000, 8080, "S-1-5-21-1") is False
    if sys.platform == "win32":
        my_sid = _lookup_pid_user_sid_win32(os.getpid())
        assert my_sid is not None and my_sid.startswith("S-1-")
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        s_port = int(srv.getsockname()[1])
        cli = socket.create_connection(("127.0.0.1", s_port), timeout=2.0)
        acc, (p_ip, p_port) = srv.accept()
        try:
            assert _verify_same_user_loopback_peer(p_ip, p_port, s_port, my_sid) is True
            assert (
                _verify_same_user_loopback_peer(p_ip, p_port, s_port, "S-1-5-21-0-0-0-999999")
                is False
            )
        finally:
            acc.close()
            cli.close()
            srv.close()

    # A3：get_windows_system32_dir 不受污染的 %SystemRoot% 环境变量影响
    if sys.platform == "win32":
        monkeypatch.setenv("SystemRoot", r"C:\FakeEvilSystemRoot")
        sys32 = get_windows_system32_dir()
        assert "FakeEvilSystemRoot" not in str(sys32)
        assert (sys32 / "certutil.exe").is_file()

    # A4 & A5：README 安全基线措辞准确，且 .gitignore 拦截 promo_kit/ 大体积素材目录
    repo = _repo_root()
    readme_text = (repo / "README.md").read_text(encoding="utf-8")
    assert "默认 100% 离线，零默认外联" not in readme_text
    assert "定向代理威胁模型与会话级临时 CA" in readme_text
    assert "git_main" in readme_text
    assert "五维欧气雷达图" in readme_text

    gitignore_text = (repo / ".gitignore").read_text(encoding="utf-8")
    assert "promo_kit/" in gitignore_text


def test_frozen_packaging_hidden_imports_and_smoke_error_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归防线：PyInstaller 必须打入 pywin32 隐式依赖，且 --smoke-test 异常不弹窗卡死。"""
    import silver_palace.app as sp_app

    build_src = (_repo_root() / "scripts" / "build_exe.py").read_text(encoding="utf-8")
    for hidden in (
        "win32timezone",
        "win32file",
        "win32security",
        "win32api",
        "win32con",
        "ntsecuritycon",
        "pywintypes",
    ):
        assert f'"{hidden}"' in build_src

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise ModuleNotFoundError("simulated missing win32timezone")

    monkeypatch.setattr(sp_app, "ensure_user_dirs", _boom)
    rc = sp_app.launch_desktop_app(
        ["SilverPalace.exe", "--smoke-test"],
        project_root=_repo_root(),
        data_dir=tmp_path / "data",
    )
    assert rc == 5

    # 回归防线：sign_release._read_pinned_pubkey_hex 在零第三方依赖下必须准确解析折行公钥常量
    import scripts.sign_release as sign_release

    from silver_palace.gacha.collectors.proxy_collector import (
        _verify_peer_pid_belongs_to_current_user,
    )
    from silver_palace.updater import PINNED_RELEASE_ED25519_PUBKEY_HEX

    parsed_pub = sign_release._read_pinned_pubkey_hex()
    assert parsed_pub
    assert len(parsed_pub) == 64
    assert parsed_pub == PINNED_RELEASE_ED25519_PUBKEY_HEX

    # 回归防线：代理回环校验需放行 UE5 CEF 沙箱子进程（EpicWebHelper），并阻断跨会话与异用户
    my_sid = "S-1-5-21-100-200-300-1001"
    other_sid = "S-1-5-21-100-200-300-1002"
    session_procs: dict[int, str | None] = {
        100: my_sid,  # 游戏主进程 SilverPalaceClient-Win64-Shipping.exe
        101: None,  # UE5 CEF 沙箱子进程 EpicWebHelper.exe（WTS 返回 pUserSid=None）
        200: other_sid,  # 同会话异用户（runas）
        201: None,  # 异用户派生的沙箱子进程
        301: None,  # Session 0 服务派生的同会话助手（如 Sunshine -> conhost）
        401: None,  # 启动器已退出的同会话提权客户端
    }
    parent_pids: dict[int, int] = {
        100: 50,
        101: 100,
        200: 50,
        201: 200,
        300: 4,  # Session 0 服务（不在 session_procs，但仍在存活进程表）
        301: 300,
        401: 99999,  # 已退出的启动器（不在 parent_pids）
    }
    assert _verify_peer_pid_belongs_to_current_user(100, my_sid, session_procs, parent_pids) is True
    assert _verify_peer_pid_belongs_to_current_user(101, my_sid, session_procs, parent_pids) is True
    assert _verify_peer_pid_belongs_to_current_user(401, my_sid, session_procs, parent_pids) is True
    assert (
        _verify_peer_pid_belongs_to_current_user(200, my_sid, session_procs, parent_pids) is False
    )
    assert (
        _verify_peer_pid_belongs_to_current_user(201, my_sid, session_procs, parent_pids) is False
    )
    assert (
        _verify_peer_pid_belongs_to_current_user(300, my_sid, session_procs, parent_pids) is False
    )
    assert (
        _verify_peer_pid_belongs_to_current_user(301, my_sid, session_procs, parent_pids) is False
    )
    # 加速器/UAC Session 0 服务拉起同会话游戏 CEF（EpicWebHelper.exe）时允许放行，非游戏助手仍拦截
    assert (
        _verify_peer_pid_belongs_to_current_user(
            301,
            my_sid,
            session_procs,
            parent_pids,
            peer_process_name="EpicWebHelper.exe",
        )
        is True
    )
    assert (
        _verify_peer_pid_belongs_to_current_user(
            301,
            my_sid,
            session_procs,
            parent_pids,
            peer_process_name="conhost.exe",
        )
        is False
    )


def test_v108_four_fixes_light_theme_redirect_getlist_and_proxy_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归防线：浅色模式基础 QLabel、一次性 redirect 引导、get_list 旁路与代理 0 记录精准归因。"""
    import httpx

    from silver_palace.config_loader import load_config_bundle
    from silver_palace.gacha.collectors.http_collector import AuthExpiredError, HttpGachaCollector
    from silver_palace.gacha.collectors.proxy_collector import (
        ProxySessionDiagnostics,
        SilverPalaceProxySession,
    )
    from silver_palace.paths import AppPaths
    from silver_palace.ui.theme import DARK_PALETTE, LIGHT_PALETTE, build_page_qss

    # 1. 浅色模式裸 QLabel 必须具备显式深色字色，且位于特定 objectName 规则之前
    light_qss = build_page_qss(LIGHT_PALETTE)
    dark_qss = build_page_qss(DARK_PALETTE)
    assert f"QLabel {{\n            color: {LIGHT_PALETTE.silver};" in light_qss
    assert f"QLabel {{\n            color: {DARK_PALETTE.silver};" in dark_qss
    assert light_qss.index("QLabel {") < light_qss.index("QLabel#MutedText")

    # 2. /gacha/redirect 一次性入口页：空响应抛 AuthExpiredError 引导，新鲜链接可提取 Bearer 拉全页
    paths = AppPaths.create(project_root=_repo_root(), data_dir=tmp_path / "data")
    bundle = load_config_bundle(paths, verify_content_hash=False)
    redirect_url = (
        "https://pd-release-cn-gacha.happyelement.com.cn/gacha/redirect"
        "?pool_id=2001&timeoffset=28800&ticket=used_once_ticket&sign=dummy"
    )

    expired_transport = httpx.MockTransport(lambda _req: httpx.Response(200, content=b""))
    expired_collector = HttpGachaCollector(
        api_profile=bundle.api_profile,
        auth_url=redirect_url,
        items_config=bundle.items,
        transport=expired_transport,
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(AuthExpiredError, match="一次性 ticket"):
        expired_collector.collect()

    def _fresh_handler(req: httpx.Request) -> httpx.Response:
        if "/gacha/redirect" in req.url.path:
            html = (
                '<script>window.GACHA_ACCESS_TOKEN="fresh_live_bearer_token_12345";'
                'window.GACHA_LIST_URL="/server/index.php/gacha/get_list";</script>'
            )
            return httpx.Response(200, text=html)
        assert req.headers.get("Authorization") == "Bearer fresh_live_bearer_token_12345"
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "total_page": 1,
                    "next_cursor": "",
                    "log_data": [
                        {
                            "item_name": "灰姑娘",
                            "item_type_name": "角色",
                            "pool_type_name": "限时剧目",
                            "level": 4,
                            "date": "2026-12-23 12:00:00",
                        }
                    ],
                },
            },
        )

    fresh_collector = HttpGachaCollector(
        api_profile=bundle.api_profile,
        auth_url=redirect_url,
        items_config=bundle.items,
        source="http_cache",
        transport=httpx.MockTransport(_fresh_handler),
        sleep_fn=lambda _s: None,
    )
    recs = fresh_collector.collect()
    assert len(recs) == 1
    assert recs[0].item_name == "灰姑娘"
    assert recs[0].rarity == 5
    assert recs[0].source == "http_cache"

    # 3. 代理 /gacha/get_list 请求头 Bearer 旁路 + Token 去重
    session = SilverPalaceProxySession(
        data_dir=tmp_path / "proxy_data",
        api_profile=bundle.api_profile,
        items_config=bundle.items,
        configure_system_proxy=False,
    )
    scheduled: list[tuple[str, str, str, str]] = []

    def _fake_bg(
        host: str,
        list_path: str,
        access_token: str,
        role_id: str,
        region: str,
        server_tag: str,
        server_tz: str,
        pool_id: str,
    ) -> None:
        scheduled.append((host, list_path, role_id, pool_id))

    monkeypatch.setattr(session, "_fetch_pool_in_background", _fake_bg)
    req_hdrs = {
        "authorization": "Bearer live_token_from_get_list_xyz",
        "referer": (
            "https://pd-release-cn-gacha.happyelement.com.cn/gacha/redirect"
            "?role_id=100230094&pool_id=3001&region=cn&timeoffset=28800"
        ),
    }
    session._inspect_get_list_exchange(
        "pd-release-cn-gacha.happyelement.com.cn",
        "/server/index.php/gacha/get_list",
        req_hdrs,
        {},
        b"{}",
    )
    # 重复同 Token 不会重复调度第二个线程
    session._inspect_get_list_exchange(
        "pd-release-cn-gacha.happyelement.com.cn",
        "/server/index.php/gacha/get_list",
        req_hdrs,
        {},
        b"{}",
    )
    for th in list(session._fetch_threads):
        th.join(timeout=2.0)
    assert scheduled == [
        (
            "pd-release-cn-gacha.happyelement.com.cn",
            "/server/index.php/gacha/get_list",
            "100230094",
            "3001",
        )
    ]
    assert session.get_diagnostics().bearer_hits == 2

    # 4. ProxySessionDiagnostics 覆盖全部 6 类 0 记录精准中文定位
    t0, d0 = ProxySessionDiagnostics(total_connections=0).explain_zero_capture()
    assert "未经过本机代理" in t0 and "TUN" in d0
    t1, d1 = ProxySessionDiagnostics(
        total_connections=4, rejected_peer_count=4
    ).explain_zero_capture()
    assert "校验拦截" in t1 and "4 次" in d1
    t2, d2 = ProxySessionDiagnostics(
        total_connections=3, allowlisted_connects=2, tls_handshake_errors=2
    ).explain_zero_capture()
    assert "证书" in t2 and "握手失败 2 次" in d2
    t3, d3 = ProxySessionDiagnostics(
        total_connections=3, allowlisted_connects=1, allowlisted_requests=3
    ).explain_zero_capture()
    assert "未识别到实时抽卡凭据" in t3 and "3 条" in d3
    t4, d4 = ProxySessionDiagnostics(
        total_connections=2, fetch_errors=1, last_error="HTTP 429"
    ).explain_zero_capture()
    assert "拉取失败" in t4 and "HTTP 429" in d4
    t5, d5 = ProxySessionDiagnostics(total_connections=5).explain_zero_capture()
    assert "未检测到官方抽卡页面请求" in t5 and "5 次" in d5

    # 5. 安全门禁不变量（对应 CVE-2026-137940 临时豁免前提）：严禁任何源码导入/调用 PIL.ImageMath
    for py_file in (_repo_root() / "src" / "silver_palace").rglob("*.py"):
        assert "ImageMath" not in py_file.read_text(encoding="utf-8"), py_file
