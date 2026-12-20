"""Gate 1 文件互通与安全测试：SPGF v1 往返、UTF-8-BOM CSV 防公式注入、演示数据导入。"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from silver_palace.config_loader import ApiProfileConfig, HttpRequestConfig, load_config_bundle
from silver_palace.gacha.collectors.base import CollectorProgress
from silver_palace.gacha.collectors.cache_extractor import (
    CacheExtractionError,
    CollectorDisabledError,
    discover_candidate_cache_files,
    extract_authorized_url_from_text,
    extract_url_from_cache,
)
from silver_palace.gacha.collectors.file_io import (
    CSV_FORMULA_PREFIXES,
    FileIOError,
    export_csv,
    export_spgf_json,
    import_csv,
    import_demo_data,
    import_spgf_json,
    sanitize_csv_cell,
    unsanitize_csv_cell,
)
from silver_palace.gacha.collectors.http_collector import (
    AuthExpiredError,
    HttpCollectorError,
    HttpGachaCollector,
    HttpResponseTooLargeError,
    HttpSecurityError,
    PaginationLimitError,
)
from silver_palace.gacha.collectors.window_locator import (
    VisibleWindowInfo,
    enumerate_visible_windows,
    locate_game_cache_from_window,
)
from silver_palace.models.database import Database
from silver_palace.models.schema import GachaRecordInput
from silver_palace.paths import AppPaths


def _load_bundle(tmp_path: Path) -> tuple[AppPaths, object]:
    paths = AppPaths.create(
        project_root=Path(__file__).resolve().parents[1],
        data_dir=tmp_path / "data",
    )
    return paths, load_config_bundle(paths)


def test_spgf_v1_multi_account_cross_tz_same_second_and_unknown_roundtrip(tmp_path: Path) -> None:
    paths, _ = _load_bundle(tmp_path)
    bundle = load_config_bundle(paths)

    src_db_path = tmp_path / "src.db"
    dst_db_path = tmp_path / "dst.db"
    spgf_file = tmp_path / "export_spgf_v1.json"

    with Database(src_db_path) as src_db:
        acct_cn = src_db.create_or_get_account(
            "800001", region="cn", nickname="雾都侦探A", server_timezone="Etc/GMT-8"
        )
        acct_gl = src_db.create_or_get_account(
            "900002", region="global", nickname="Detective B", server_timezone="America/New_York"
        )
        assert acct_cn.id is not None and acct_gl.id is not None

        # 同秒十连 + 未知物品 + 未知扩展字段
        cn_ten_pull = [
            GachaRecordInput(
                remote_id=str(95 + i),
                pool_type="limited_drama",
                item_id="char_arthur_silver" if i == 9 else "motive_gaslight_memo",
                item_name="亚瑟·白银" if i == 9 else "煤气灯便笺",
                item_type="character" if i == 9 else "motive",
                rarity=5 if i == 9 else 3,
                is_rate_up=True if i == 9 else False,
                pulled_at="2026-12-14T02:30:00Z",
                source_order=i + 1,
                seq_in_batch=i,
                raw_payload={"spgf_extra": {"custom_pull_tag": f"pull_{i}", "ext_ver": 42}},
            )
            for i in range(10)
        ]
        src_db.insert_records(acct_cn.id, cn_ten_pull)

        src_db.insert_records(
            acct_gl.id,
            [
                GachaRecordInput(
                    remote_id="gl_1",
                    pool_type="standard_drama",
                    item_id=None,
                    item_name="Mystery Unmapped Character",
                    item_type="unknown",
                    rarity=4,
                    pulled_at="2026-12-14T05:00:00Z",
                    seq_in_batch=0,
                    raw_payload={"spgf_extra": {"client_lang": "en-US"}},
                )
            ],
        )

        doc = export_spgf_json(src_db, spgf_file)
        assert doc.info.spgf_version == "1.0"
        assert doc.info.export_app == "SilverPalace-Toolkit"
        assert len(doc.accounts) == 2

    # 校验导出的原始 JSON 保留了 UIGF 风格 "list" 键名与未知扩展字段
    raw_json = json.loads(spgf_file.read_text(encoding="utf-8"))
    assert raw_json["info"]["spgf_version"] == "1.0"
    assert len(raw_json["accounts"][0]["list"]) == 10
    assert raw_json["accounts"][0]["list"][0]["custom_pull_tag"] == "pull_0"
    assert raw_json["accounts"][1]["region_time_zone"] == "America/New_York"

    # 导入至全新数据库验证无损往返与幂等去重
    with Database(dst_db_path) as dst_db:
        summary1 = import_spgf_json(dst_db, spgf_file, items_config=bundle.items)
        assert summary1.accounts_touched == 2
        assert summary1.total_records_read == 11
        assert summary1.inserted_count == 11
        assert summary1.skipped_count == 0
        assert summary1.unknown_item_count == 1

        # 重复导入完全幂等
        summary2 = import_spgf_json(dst_db, spgf_file, items_config=bundle.items)
        assert summary2.inserted_count == 0
        assert summary2.skipped_count == 11

        dst_cn = dst_db.get_account_by_uid("800001", region="cn")
        dst_gl = dst_db.get_account_by_uid("900002", region="global")
        assert dst_cn is not None and dst_cn.id is not None
        assert dst_gl is not None and dst_gl.id is not None
        assert dst_gl.server_timezone == "America/New_York"

        cn_recs = dst_db.list_records(dst_cn.id)
        assert len(cn_recs) == 10
        assert [r.seq_in_batch for r in cn_recs] == list(range(10))
        assert cn_recs[0].raw_payload == {
            "spgf_extra": {"custom_pull_tag": "pull_0", "ext_ver": 42}
        }

        gl_recs = dst_db.list_records(dst_gl.id)
        assert len(gl_recs) == 1
        assert gl_recs[0].item_id is None
        assert gl_recs[0].item_type == "unknown"
        assert gl_recs[0].raw_payload == {"spgf_extra": {"client_lang": "en-US"}}


def test_csv_formula_injection_neutralization_and_bom_roundtrip(tmp_path: Path) -> None:
    paths, _ = _load_bundle(tmp_path)
    bundle = load_config_bundle(paths)

    # 覆盖全部 6 种公式注入前导字符：= + - @ \t \r
    payloads = [
        "=CMD|' /C calc'!A0",
        "+SUM(1,2)",
        "-10+20",
        "@SUM(A1:A10)",
        "\t=1+1",
        '\r=HYPERLINK("http://evil.invalid")',
    ]
    for sample in payloads:
        sanitized = sanitize_csv_cell(sample)
        assert sanitized.startswith("'")
        assert sanitized[1:] == sample
        assert unsanitize_csv_cell(sanitized) == sample

    src_db_path = tmp_path / "csv_src.db"
    dst_db_path = tmp_path / "csv_dst.db"
    csv_file = tmp_path / "gacha_export.csv"

    with Database(src_db_path) as src_db:
        acct = src_db.create_or_get_account("700001", nickname='=HYPERLINK("x")')
        assert acct.id is not None
        records = [
            GachaRecordInput(
                remote_id=f"c{idx}",
                pool_type="standard_drama",
                item_name=text,
                item_type="unknown",
                rarity=3,
                pulled_at="2026-12-14T06:00:00Z",
                seq_in_batch=idx,
            )
            for idx, text in enumerate(payloads)
        ]
        src_db.insert_records(acct.id, records)
        exported_count = export_csv(src_db, csv_file)
        assert exported_count == len(payloads)

    # 校验 UTF-8 BOM 与所有危险单元格均已加前导单引号中和
    raw_bytes = csv_file.read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf")

    with csv_file.open("r", encoding="utf-8-sig", newline="") as fp:
        rows = list(csv.reader(fp))
    assert len(rows) == len(payloads) + 1
    header = rows[0]
    nickname_col = header.index("nickname")
    name_col = header.index("item_name")
    for data_row in rows[1:]:
        assert data_row[nickname_col].startswith("'=")
        assert data_row[name_col].startswith("'")
        assert data_row[name_col][1] in CSV_FORMULA_PREFIXES

    # 往返导入新数据库：精确还原且二次导入幂等
    with Database(dst_db_path) as dst_db:
        summary = import_csv(dst_db, csv_file, items_config=bundle.items)
        assert summary.inserted_count == len(payloads)
        assert summary.skipped_count == 0

        acct_re = dst_db.get_account_by_uid("700001")
        assert acct_re is not None and acct_re.id is not None
        assert acct_re.nickname == '=HYPERLINK("x")'
        recs = dst_db.list_records(acct_re.id)
        # item_name 经 strip 后校验非空白字符一致
        assert [r.item_name for r in recs] == [p.strip() for p in payloads]

        summary_dup = import_csv(dst_db, csv_file, items_config=bundle.items)
        assert summary_dup.inserted_count == 0
        assert summary_dup.skipped_count == len(payloads)


def test_minimal_csv_import_with_local_time_and_alias_mapping(tmp_path: Path) -> None:
    paths, _ = _load_bundle(tmp_path)
    bundle = load_config_bundle(paths)

    minimal_csv = tmp_path / "manual_sheet.csv"
    minimal_csv.write_text(
        "pool_type,item_name,rarity,pulled_at\n"
        "limited_drama,Cynthia II,5,2026-12-14 10:00:00\n"
        "limited_drama,Unlisted Relic,4,2026-12-14 10:00:00\n",
        encoding="utf-8",
    )

    with Database(tmp_path / "min_csv.db") as db:
        summary = import_csv(
            db,
            minimal_csv,
            items_config=bundle.items,
            default_uid="600001",
            default_region="cn",
            default_timezone="Etc/GMT-8",
        )
        assert summary.inserted_count == 2
        assert summary.unknown_item_count == 1
        acct = db.get_account_by_uid("600001")
        assert acct is not None and acct.id is not None
        recs = db.list_records(acct.id)
        assert recs[0].item_id == "char_cynthia_ii"
        assert recs[0].item_type == "character"
        assert recs[0].pulled_at == "2026-12-14T02:00:00Z"
        assert recs[1].item_id is None
        assert recs[1].item_type == "unknown"


def test_import_demo_data_offline_end_to_end(tmp_path: Path) -> None:
    paths, _ = _load_bundle(tmp_path)
    bundle = load_config_bundle(paths)

    with Database(tmp_path / "demo.db") as db:
        first = import_demo_data(db, paths, items_config=bundle.items)
        assert first.accounts_touched == 1
        assert first.inserted_count == 10
        assert first.skipped_count == 0

        # 二次导入演示数据严格幂等
        second = import_demo_data(db, paths, items_config=bundle.items)
        assert second.inserted_count == 0
        assert second.skipped_count == 10

        acct = db.get_account_by_uid("100000001")
        assert acct is not None and acct.id is not None
        recs = db.list_records(acct.id, source="demo")
        assert len(recs) == 10


def test_spgf_local_time_conversion_redaction_and_csv_error_reporting(tmp_path: Path) -> None:
    """自查回归：SPGF 兼容无时区本地时间+扩展字段数值脱敏；CSV 非法行输出带行号中文报错。"""
    paths, _ = _load_bundle(tmp_path)
    bundle = load_config_bundle(paths)

    spgf_local = tmp_path / "spgf_local.json"
    spgf_local.write_text(
        json.dumps(
            {
                "info": {
                    "spgf_version": "1.0",
                    "export_app": "ThirdPartyTool",
                    "export_timestamp": 1797210000,
                },
                "accounts": [
                    {
                        "uid": "777001",
                        "region": "cn",
                        "region_time_zone": "Etc/GMT-8",
                        "nickname": "互通测试",
                        "list": [
                            {
                                "pool_type": "limited_drama",
                                "item_name": "Cynthia II",
                                "rarity": 5,
                                "pulled_at": "2026-12-14 10:00:00",
                                "token": 987654,
                                "authkey": "my secret with space",
                                "custom_note": "ok",
                            }
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with Database(tmp_path / "compat.db") as db:
        summary = import_spgf_json(db, spgf_local, items_config=bundle.items)
        assert summary.inserted_count == 1
        acct = db.get_account_by_uid("777001")
        assert acct is not None and acct.id is not None
        rec = db.list_records(acct.id)[0]
        assert rec.pulled_at == "2026-12-14T02:00:00Z"
        assert rec.item_id == "char_cynthia_ii"
        assert rec.raw_payload == {
            "spgf_extra": {
                "token": "[REDACTED]",
                "authkey": "[REDACTED]",
                "custom_note": "ok",
            }
        }

        # CSV 非法日期与非法时区应报告带精确行号的 FileIOError
        bad_time_csv = tmp_path / "bad_time.csv"
        bad_time_csv.write_text(
            "pool_type,item_name,rarity,pulled_at\nlimited_drama,亚瑟·白银,5,NOT-A-DATE\n",
            encoding="utf-8",
        )
        with pytest.raises(FileIOError, match="第 2 行"):
            import_csv(db, bad_time_csv, default_uid="777001")

        bad_tz_csv = tmp_path / "bad_tz.csv"
        bad_tz_csv.write_text(
            "uid,server_timezone,pool_type,item_name,rarity,pulled_at\n"
            "777001,Mars/Olympus,limited_drama,亚瑟·白银,5,2026-12-14T02:00:00Z\n",
            encoding="utf-8",
        )
        with pytest.raises(FileIOError, match="第 2 行"):
            import_csv(db, bad_tz_csv)


# ---------------------------------------------------------------------------
# Gate 2：预留缓存提取与 HTTP 采集器 MockTransport 端到端及安全硬边界（P0-02 / P2-SEC-03）
# ---------------------------------------------------------------------------


def _enabled_api_profile(
    base_profile: ApiProfileConfig,
    *,
    allowed_hosts: list[str] | None = None,
    page_size: int = 5,
    max_pages: int = 10,
    max_records: int = 100,
    max_response_bytes: int = 65_536,
    max_retries: int = 2,
    total_timeout_s: float = 30.0,
    log_paths: list[str] | None = None,
) -> ApiProfileConfig:
    payload: dict[str, Any] = base_profile.model_dump(mode="python")
    payload["enabled"] = True
    payload["allowed_hosts"] = allowed_hosts or ["gacha.silverpalace.test"]
    payload["pagination"]["page_size"] = page_size
    payload["pagination"]["max_pages"] = max_pages
    payload["pagination"]["max_records"] = max_records
    payload["pagination"]["max_response_bytes"] = max_response_bytes
    payload["pagination"]["max_retries"] = max_retries
    payload["pagination"]["total_timeout_s"] = total_timeout_s
    payload["pagination"]["request_interval_ms"] = 50
    payload["cache_discovery"]["log_relative_paths"] = log_paths or ["logs/game_webview.log"]
    payload["url_extraction"]["url_pattern"] = (
        r"https://[a-zA-Z0-9.-]+/gacha/records\?[^\s\"'<>\x00-\x1f\x7f]+"
    )
    payload["response_mapping"] = {
        "list_path": "data.list",
        "remote_id": "id",
        "pool_type": "pool_type",
        "raw_item_id": "item_id",
        "item_name": "name",
        "item_type": "item_type",
        "rarity": "rarity",
        "pulled_at": "time",
        "source_order": "order",
    }
    return ApiProfileConfig.model_validate(payload)


def test_default_disabled_feature_flag_blocks_cache_and_http_collectors(tmp_path: Path) -> None:
    """P0-02：当 api_profile.enabled=False 时，缓存提取与 HTTP 采集均安全拒绝。"""
    paths, _ = _load_bundle(tmp_path)
    bundle = load_config_bundle(paths)
    disabled_profile = bundle.api_profile.model_copy(update={"enabled": False})

    with pytest.raises(CollectorDisabledError, match="默认处于关闭状态"):
        extract_url_from_cache(disabled_profile, game_root=tmp_path)

    collector = HttpGachaCollector(
        api_profile=disabled_profile,
        auth_url="https://pd-release-cn-gacha.happyelement.com.cn/gacha/redirect?ticket=secret",
    )
    with pytest.raises(CollectorDisabledError, match="默认处于关闭状态"):
        collector.collect()


def test_cache_extractor_reads_latest_valid_https_url_and_cleans_temp_copy(tmp_path: Path) -> None:
    """验证只读防锁拷贝提取最新合法 HTTPS 授权 URL、脱敏展示及读取后立即销毁临时副本。"""
    paths, _ = _load_bundle(tmp_path)
    bundle = load_config_bundle(paths)
    profile = _enabled_api_profile(bundle.api_profile)

    game_root = tmp_path / "game_client"
    log_file = game_root / "logs" / "game_webview.log"
    log_file.parent.mkdir(parents=True)
    temp_root = tmp_path / "isolated_tmp"

    # 混合二进制噪音、旧链接、非 HTTPS/非白名单链接与最新合法链接
    blob = (
        b"\x00\xffBIN"
        b"https://gacha.silverpalace.test/gacha/records?authkey=OLD_KEY_111&region=cn\x00"
        b"http://gacha.silverpalace.test/gacha/records?authkey=INSECURE_HTTP\x00"
        b"https://evil.attacker.invalid/gacha/records?authkey=EVIL_HOST\x00"
        b"https://gacha.silverpalace.test/gacha/records?authkey=FRESH_SECRET_999&token=TK888\x00"
    )
    log_file.write_bytes(blob)

    result = extract_url_from_cache(profile, game_root=game_root, temp_root=temp_root)
    assert "FRESH_SECRET_999" in result.auth_url
    assert "FRESH_SECRET_999" not in result.redacted_url
    assert "TK888" not in result.redacted_url
    assert "[REDACTED]" in result.redacted_url
    # 临时目录绝无残留副本文件
    assert list(temp_root.iterdir()) == []

    # 无匹配链接时抛出 CacheExtractionError
    log_file.write_bytes(b"no urls here")
    with pytest.raises(CacheExtractionError, match="未在配置"):
        extract_url_from_cache(profile, game_root=game_root, temp_root=temp_root)


def test_http_collector_mock_multipage_same_second_and_incremental_early_stop(
    tmp_path: Path,
) -> None:
    """MockTransport 端到端：每页 5 条切分同秒十连、规范映射、进度脱敏与增量早停。"""
    paths, _ = _load_bundle(tmp_path)
    bundle = load_config_bundle(paths)
    profile = _enabled_api_profile(bundle.api_profile, page_size=5)

    # 构造 10 条同秒十连记录（id: 1001..1010，倒序分页每页 5 条）
    # 其中第 4 抽（id=1004）为 5★ Cynthia II
    all_desc_items = [
        {
            "id": str(1000 + i),
            "pool_type": "limited_drama",
            "item_id": str(5000 + i),
            "name": "Cynthia II" if i == 4 else "煤气灯便笺",
            "item_type": "character" if i == 4 else "motive",
            "rarity": 5 if i == 4 else 3,
            "time": "2026-12-14 10:00:00",
            "order": None,
        }
        for i in range(10, 0, -1)
    ]

    call_log: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        call_log.append(str(request.url))
        qs = parse_qs(urlparse(str(request.url)).query)
        end_id = qs.get("end_id", ["0"])[0]
        if end_id == "0":
            page_items = all_desc_items[:5]  # 1010..1006
        elif end_id == "1006":
            page_items = all_desc_items[5:]  # 1005..1001
        else:
            page_items = []
        return httpx.Response(
            200, json={"retcode": 0, "message": "ok", "data": {"list": page_items}}
        )

    progress_events: list[CollectorProgress] = []
    auth_url = "https://gacha.silverpalace.test/gacha/records?authkey=MY_SECRET_TOKEN_XYZ"

    collector = HttpGachaCollector(
        api_profile=profile,
        auth_url=auth_url,
        pool_types=["limited_drama"],
        items_config=bundle.items,
        transport=httpx.MockTransport(_handler),
        sleep_fn=lambda _s: None,
    )
    records = collector.collect(on_progress=progress_events.append)

    assert len(records) == 10
    assert [r.remote_id for r in records] == [str(1000 + i) for i in range(1, 11)]
    assert [r.seq_in_batch for r in records] == list(range(10))
    # 英文别名自动映射至规范 item_id，且本地时间自动转 UTC
    assert records[3].item_id == "char_cynthia_ii"
    assert records[3].pulled_at == "2026-12-14T02:00:00Z"
    assert len(progress_events) == 2
    assert all("MY_SECRET_TOKEN_XYZ" not in ev.message for ev in progress_events)

    # 增量早停：假设 id=1008 已在本地库中，第 1 页命中后必须立即早停，绝不请求第 2 页！
    call_log.clear()
    inc_collector = HttpGachaCollector(
        api_profile=profile,
        auth_url=auth_url,
        pool_types=["limited_drama"],
        items_config=bundle.items,
        existing_remote_ids={"1008", "1007", "1006"},
        transport=httpx.MockTransport(_handler),
        sleep_fn=lambda _s: None,
    )
    fresh = inc_collector.collect()
    assert len(call_log) == 1
    assert [r.remote_id for r in fresh] == ["1009", "1010"]


def test_http_collector_security_hard_boundaries_redirects_oversize_loops_and_auth(
    tmp_path: Path,
) -> None:
    """P2-SEC-03：覆盖非 HTTPS、非白名单、恶意重定向、超大响应、分页死循环、超时重试与过期凭据。"""
    paths, _ = _load_bundle(tmp_path)
    bundle = load_config_bundle(paths)
    profile = _enabled_api_profile(
        bundle.api_profile,
        page_size=2,
        max_pages=3,
        max_response_bytes=512,
        max_retries=2,
    )
    valid_url = "https://gacha.silverpalace.test/gacha/records?authkey=DO_NOT_LEAK_SECRET"

    # 1. 非 HTTPS、非白名单域名、非 443 端口与 userinfo 混淆一律拦截
    for bad_url in (
        "http://gacha.silverpalace.test/gacha/records?authkey=x",
        "https://evil.attacker.invalid/gacha/records?authkey=x",
        "https://gacha.silverpalace.test:8443/gacha/records?authkey=x",
        "https://gacha.silverpalace.test@evil.invalid/gacha/records?authkey=x",
    ):
        c = HttpGachaCollector(
            api_profile=profile,
            auth_url=bad_url,
            pool_types=["limited_drama"],
            transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
            sleep_fn=lambda _s: None,
        )
        with pytest.raises(HttpSecurityError):
            c.collect()

    # 2. 恶意重定向：302 跳转至非白名单域名或降级为 HTTP 必须立即拦截
    def _evil_redirect(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302, headers={"Location": "https://evil.attacker.invalid/steal?authkey=x"}
        )

    c_redir_host = HttpGachaCollector(
        api_profile=profile,
        auth_url=valid_url,
        pool_types=["limited_drama"],
        transport=httpx.MockTransport(_evil_redirect),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(HttpSecurityError, match="恶意重定向"):
        c_redir_host.collect()

    def _http_downgrade_redirect(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://gacha.silverpalace.test/gacha"})

    c_redir_http = HttpGachaCollector(
        api_profile=profile,
        auth_url=valid_url,
        pool_types=["limited_drama"],
        transport=httpx.MockTransport(_http_downgrade_redirect),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(HttpSecurityError, match="仅允许 HTTPS"):
        c_redir_http.collect()

    # 白名单内合法 HTTPS 302 跳转应正常通过
    def _safe_redirect(req: httpx.Request) -> httpx.Response:
        if "redirected=1" not in str(req.url):
            return httpx.Response(
                302,
                headers={"Location": "https://gacha.silverpalace.test/gacha/records?redirected=1"},
            )
        return httpx.Response(200, json={"retcode": 0, "data": {"list": []}})

    c_safe_redir = HttpGachaCollector(
        api_profile=profile,
        auth_url=valid_url,
        pool_types=["limited_drama"],
        transport=httpx.MockTransport(_safe_redirect),
        sleep_fn=lambda _s: None,
    )
    assert c_safe_redir.collect() == []

    # 3. 超大响应体（> 512 字节）流式中止
    c_big = HttpGachaCollector(
        api_profile=profile,
        auth_url=valid_url,
        pool_types=["limited_drama"],
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, content=b"{" + b" " * 2048 + b"}")
        ),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(HttpResponseTooLargeError, match="超出安全上限"):
        c_big.collect()

    # 4. 分页死循环保护（反复返回相同 remote_id）
    stuck_page = {
        "retcode": 0,
        "data": {
            "list": [
                {"id": "10", "name": "煤气灯便笺", "rarity": 3, "time": "2026-12-14T02:00:00Z"},
                {"id": "9", "name": "煤气灯便笺", "rarity": 3, "time": "2026-12-14T02:00:00Z"},
            ]
        },
    }
    c_loop = HttpGachaCollector(
        api_profile=profile,
        auth_url=valid_url,
        pool_types=["limited_drama"],
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=stuck_page)),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(PaginationLimitError, match="死循环"):
        c_loop.collect()

    # 5. 超出 max_pages=3 保护
    page_counter = {"n": 0}

    def _endless_pages(_req: httpx.Request) -> httpx.Response:
        page_counter["n"] += 1
        base = 100 - page_counter["n"] * 2
        return httpx.Response(
            200,
            json={
                "retcode": 0,
                "data": {
                    "list": [
                        {
                            "id": str(base),
                            "name": "煤气灯便笺",
                            "rarity": 3,
                            "time": "2026-12-14T02:00:00Z",
                        },
                        {
                            "id": str(base - 1),
                            "name": "煤气灯便笺",
                            "rarity": 3,
                            "time": "2026-12-14T02:00:00Z",
                        },
                    ]
                },
            },
        )

    c_max_pages = HttpGachaCollector(
        api_profile=profile,
        auth_url=valid_url,
        pool_types=["limited_drama"],
        transport=httpx.MockTransport(_endless_pages),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(PaginationLimitError, match="分页次数超过上限"):
        c_max_pages.collect()

    # 6. 过期凭据（业务 retcode=-100）立即抛出 AuthExpiredError 且不泄露凭据
    c_expired = HttpGachaCollector(
        api_profile=profile,
        auth_url=valid_url,
        pool_types=["limited_drama"],
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"retcode": -100, "message": "authkey timeout"})
        ),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(AuthExpiredError) as exp_info:
        c_expired.collect()
    assert "DO_NOT_LEAK_SECRET" not in str(exp_info.value)

    # 7. 429 限流 -> 指数退避重试后成功；持续超时则耗尽重试并脱敏报错
    attempts = {"count": 0}

    def _flaky_429(_req: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(429)
        return httpx.Response(200, json={"retcode": 0, "data": {"list": []}})

    backoff_sleeps: list[float] = []
    c_retry_ok = HttpGachaCollector(
        api_profile=profile,
        auth_url=valid_url,
        pool_types=["limited_drama"],
        transport=httpx.MockTransport(_flaky_429),
        sleep_fn=backoff_sleeps.append,
    )
    assert c_retry_ok.collect() == []
    assert attempts["count"] == 2
    assert len(backoff_sleeps) == 1

    def _always_timeout(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timeout on {req.url}")

    c_timeout = HttpGachaCollector(
        api_profile=profile,
        auth_url=valid_url,
        pool_types=["limited_drama"],
        transport=httpx.MockTransport(_always_timeout),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(HttpCollectorError, match="超时或传输失败") as t_exc:
        c_timeout.collect()
    assert "DO_NOT_LEAK_SECRET" not in str(t_exc.value)


def test_cache_heuristic_discovery_and_single_file_extraction(tmp_path: Path) -> None:
    """验证 UE5/CEF WebView 缓存目录启发式探测与单文件 data_2 直接提取授权 URL 且销毁临时副本。"""
    paths, _ = _load_bundle(tmp_path)
    bundle = load_config_bundle(paths)

    game_dir = tmp_path / "SilverPalaceGame"
    cache_bin = game_dir / "webCaches" / "2.28.0.0" / "Cache" / "Cache_Data" / "data_2"
    cache_bin.parent.mkdir(parents=True)
    cache_bin.write_bytes(
        b"\x00\x01binary_header\x00"
        b"https://gacha.silverpalace.test/gacha/records?authkey=CACHE_SECRET_999&lang=zh-cn"
        b"\x00trailing"
    )
    log_file = game_dir / "Saved" / "Logs" / "SilverPalace.log"
    log_file.parent.mkdir(parents=True)
    log_file.write_text("boot log without url\n", encoding="utf-8")

    # 1. 即使 api_profile.enabled=False，纯离线目录探测仅统计候选文件元数据、不读凭据
    discovered = discover_candidate_cache_files(
        game_dir, bundle.api_profile, include_heuristics=True
    )
    labels = [d.relative_label for d in discovered]
    assert any(lbl.endswith("data_2") for lbl in labels)
    assert any(lbl.endswith("SilverPalace.log") for lbl in labels)

    # 2. 启用后支持按目录启发式或直接传单文件 data_2 提取最新授权 URL，且销毁临时副本
    enabled_profile = _enabled_api_profile(bundle.api_profile)
    temp_dir = tmp_path / "cache_tmp"
    res_dir = extract_url_from_cache(
        enabled_profile,
        game_root=game_dir,
        temp_root=temp_dir,
        include_heuristics=True,
    )
    assert "CACHE_SECRET_999" in res_dir.auth_url
    assert "CACHE_SECRET_999" not in res_dir.redacted_url
    assert list(temp_dir.glob("*")) == []

    res_file = extract_url_from_cache(
        enabled_profile,
        game_root=cache_bin,
        temp_root=temp_dir,
    )
    assert res_file.auth_url == res_dir.auth_url
    assert list(temp_dir.glob("*")) == []


def test_window_locator_finds_ue5_and_appdata_cache_while_ignoring_browsers_and_self(
    tmp_path: Path,
) -> None:
    """验证纯只读游戏窗口探测：自动排除浏览器/本工具自身，支持 UE5 嵌套路径与 AppData 缓存定位。"""
    paths, _ = _load_bundle(tmp_path)
    bundle = load_config_bundle(paths)

    # 1. 构造 UE5 目录结构：.../SilverPalace/Binaries/Win64/SilverPalace-Win64-Shipping.exe
    ue_root = tmp_path / "InstallDrive" / "SilverPalace"
    ue_exe = ue_root / "Binaries" / "Win64" / "SilverPalace-Win64-Shipping.exe"
    ue_exe.parent.mkdir(parents=True)
    ue_exe.write_bytes(b"MZ_FAKE_EXE")

    cache_file = ue_root / "Saved" / "webcache_4430" / "Cache" / "Cache_Data" / "data_2"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_bytes(b"mock_ue5_webview_cache_bytes")

    # 同时构造会造成误判的浏览器窗口与本工具自身窗口
    fake_chrome = tmp_path / "Browsers" / "chrome.exe"
    fake_chrome.parent.mkdir(parents=True)
    fake_chrome.write_bytes(b"fake")
    fake_self_dir = tmp_path / "SelfToolkit"
    fake_self_exe = fake_self_dir / "SilverPalace.exe"
    fake_self_dir.mkdir(parents=True)
    fake_self_exe.write_bytes(b"fake")

    fake_windows = [
        VisibleWindowInfo(
            hwnd=1001,
            pid=99001,
            title="白银之城 抽卡攻略 - Google Chrome",
            executable_path=fake_chrome,
        ),
        VisibleWindowInfo(
            hwnd=1002,
            pid=99002,
            title="SilverPalace-Toolkit v0.1.0 — 白银之城侦探手账",
            executable_path=fake_self_exe,
        ),
        VisibleWindowInfo(
            hwnd=1003,
            pid=99003,
            title="白银之城",
            executable_path=ue_exe,
        ),
    ]

    located = locate_game_cache_from_window(
        bundle.api_profile,
        window_provider=lambda: fake_windows,
        local_appdata_roots=[tmp_path / "EmptyAppData"],
        current_project_root=fake_self_dir,
    )
    assert located is not None
    assert located.window_title == "白银之城"
    assert located.pid == 99003
    assert located.game_root == ue_root.resolve()
    assert located.cache_target_path == ue_root.resolve()
    assert len(located.cache_files) == 1
    assert located.cache_files[0].path == cache_file.resolve()

    # 2. 当游戏安装盘无缓存而缓存落在 %LOCALAPPDATA%\SilverPalace\Saved 下时，自动命中 AppData 缓存
    cache_file.unlink()
    appdata_base = tmp_path / "FakeLocalAppData"
    appdata_cache = (
        appdata_base / "SilverPalace" / "Saved" / "webcache" / "Cache" / "Cache_Data" / "data_2"
    )
    appdata_cache.parent.mkdir(parents=True)
    appdata_cache.write_bytes(b"appdata_webview_cache")

    located_appdata = locate_game_cache_from_window(
        bundle.api_profile,
        window_provider=lambda: [fake_windows[2]],
        local_appdata_roots=[appdata_base],
        current_project_root=fake_self_dir,
    )
    assert located_appdata is not None
    assert located_appdata.game_root == ue_root.resolve()
    assert located_appdata.cache_target_path == (appdata_base / "SilverPalace").resolve()
    assert len(located_appdata.cache_files) == 1
    assert located_appdata.cache_files[0].path == appdata_cache.resolve()

    # 3. 无匹配游戏窗口时优雅返回 None，且真实系统枚举不抛异常
    assert (
        locate_game_cache_from_window(
            bundle.api_profile,
            window_provider=lambda: fake_windows[:2],
            local_appdata_roots=[],
            current_project_root=fake_self_dir,
        )
        is None
    )
    live_windows = enumerate_visible_windows()
    assert isinstance(live_windows, list)


def test_http_collector_post_json_spa_hash_and_clipboard_extraction(tmp_path: Path) -> None:
    """验证 POST+JSON、SPA Hash 链接、single 单次全量模式、307 重检与剪贴板白名单识别。"""
    paths, _ = _load_bundle(tmp_path)
    bundle = load_config_bundle(paths)

    post_profile = bundle.api_profile.model_copy(
        update={
            "enabled": True,
            "allowed_hosts": ["gacha.silverpalace.test", "api.silverpalace.test"],
            "pagination": bundle.api_profile.pagination.model_copy(
                update={"mode": "single", "request_interval_ms": 50}
            ),
            "request": HttpRequestConfig(
                method="POST",
                endpoint_url="https://api.silverpalace.test/gacha/query",
                pool_param="cardPoolType",
                pool_type_map={"limited_drama": "1"},
                body_param_map={
                    "record_id": "recordId",
                    "player_id": "playerId",
                    "svr_id": "serverId",
                },
                static_body={"languageCode": "zh-Hans"},
                headers={"X-Client-Channel": "desktop"},
            ),
            "response_mapping": bundle.api_profile.response_mapping.model_copy(
                update={
                    "list_path": "data",
                    "pool_type": "pool_type",
                    "item_name": "name",
                    "item_type": "item_type",
                    "rarity": "rarity",
                    "pulled_at": "time",
                }
            ),
        }
    )

    # 1. 剪贴板链接识别：从混杂文字中提取 SPA Hash 授权链接并自动脱敏，同时拒绝非白名单域名
    clip_text = (
        "请勿外泄：https://gacha.silverpalace.test/index.html"
        "#/record?record_id=REC_SECRET_88&player_id=1001&svr_id=cn1&token=TOK_HIDDEN_99"
    )
    clip_match = extract_authorized_url_from_text(clip_text, post_profile)
    assert clip_match is not None
    assert "REC_SECRET_88" in clip_match.auth_url
    assert "TOK_HIDDEN_99" not in clip_match.redacted_url
    assert (
        extract_authorized_url_from_text(
            "https://evil.example/gacha/records?token=abc", post_profile
        )
        is None
    )

    # 2. POST + JSON Body（支持 307 同白名单跳转后继续 POST JSON，并解析 {code: 0, data: [...]}）
    captured_bodies: list[dict[str, Any]] = []
    captured_headers: list[str] = []

    def _post_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/gacha/query":
            assert request.method == "POST"
            return httpx.Response(
                307,
                headers={"Location": "https://api.silverpalace.test/gacha/query/v2"},
            )
        assert request.method == "POST"
        assert request.url.path == "/gacha/query/v2"
        body = json.loads(request.content.decode("utf-8"))
        captured_bodies.append(body)
        captured_headers.append(request.headers.get("X-Client-Channel", ""))
        return httpx.Response(
            200,
            json={
                "code": 0,
                "message": "success",
                "data": [
                    {
                        "id": "post_rec_1",
                        "pool_type": "limited_drama",
                        "item_id": "char_ashley",
                        "name": "灰姑娘",
                        "item_type": "character",
                        "rarity": 5,
                        "time": "2026-12-14 12:30:00",
                        "order": 1,
                    }
                ],
            },
        )

    collector = HttpGachaCollector(
        api_profile=post_profile,
        auth_url=clip_match.auth_url,
        pool_types=["limited_drama"],
        items_config=bundle.items,
        transport=httpx.MockTransport(_post_handler),
        sleep_fn=lambda _s: None,
    )
    records = collector.collect()
    assert len(records) == 1
    assert records[0].item_name == "灰姑娘"
    assert records[0].item_id == "char_ashley"
    assert captured_headers == ["desktop"]
    assert captured_bodies == [
        {
            "languageCode": "zh-Hans",
            "recordId": "REC_SECRET_88",
            "playerId": "1001",
            "serverId": "cn1",
            "cardPoolType": "1",
        }
    ]

    # 3. 非白名单 endpoint_url 与覆盖 Host 头均被严格拦截
    evil_endpoint_profile = post_profile.model_copy(
        update={
            "request": post_profile.request.model_copy(
                update={"endpoint_url": "https://evil.example.com/gacha/query"}
            )
        }
    )
    with pytest.raises(HttpSecurityError, match="白名单"):
        HttpGachaCollector(
            api_profile=evil_endpoint_profile,
            auth_url=clip_match.auth_url,
            pool_types=["limited_drama"],
            transport=httpx.MockTransport(_post_handler),
            sleep_fn=lambda _s: None,
        ).collect()

    with pytest.raises(ValueError, match="Host"):
        HttpRequestConfig(headers={"Host": "spoof.example"})


def test_launcher_binding_cef128_webcache_and_shared_readonly_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """实测官方预下载架构：启动器绑定解析、CEF3 Chromium 128 缓存通配符与共享只读兜底。"""
    paths, _ = _load_bundle(tmp_path)
    bundle = load_config_bundle(paths)

    # 1. 构造与官方预下载一致的目录结构（含 LevelDB 噪音与 webcache_6613_1/Default）
    game_root = tmp_path / "Silver Palace"
    exe_file = (
        game_root / "SilverPalace" / "Binaries" / "Win64" / "SilverPalaceClient-Win64-Shipping.exe"
    )
    exe_file.parent.mkdir(parents=True)
    exe_file.write_bytes(b"MZ")

    # 噪音文件（应被启发式扫描跳过，不占满候选名额）
    noise_log = (
        game_root
        / "SilverPalace"
        / "Saved"
        / "webcache_6613_1"
        / "Default"
        / "Extension Rules"
        / "000003.log"
    )
    noise_log.parent.mkdir(parents=True)
    noise_log.write_text("leveldb noise", encoding="utf-8")

    # 真实 CEF3 128 缓存路径
    cache_data2 = (
        game_root
        / "SilverPalace"
        / "Saved"
        / "webcache_6613_1"
        / "Default"
        / "Cache"
        / "Cache_Data"
        / "data_2"
    )
    cache_data2.parent.mkdir(parents=True)
    cache_data2.write_bytes(
        b"\x00\x01https://gacha.silverpalace.test/gacha/records?authkey=LIVE_TOKEN_999&lang=zh-cn\x00"
    )

    # 构造官方 CN 启动器绑定文件（含官方键名 SilverPalacerPath）
    roaming = tmp_path / "Roaming"
    binding_file = roaming / "SilverPalaceLauncherCN" / "game_install_binding.conf.dat"
    binding_file.parent.mkdir(parents=True)
    binding_file.write_text(
        json.dumps([{"SilverPalacerPath": str(game_root), "version": 1}], ensure_ascii=False)
        + "\ndeadbeef\n",
        encoding="utf-8",
    )

    # 2. 模拟管理员提权运行（窗口列表为空），验证经启动器绑定秒级定位游戏目录与缓存
    located = locate_game_cache_from_window(
        bundle.api_profile,
        window_provider=lambda: [],
        local_appdata_roots=[tmp_path / "LocalAppData"],
        launcher_binding_roots=[roaming],
    )
    assert located is not None
    assert located.game_root == game_root.resolve()
    assert located.executable_path == exe_file.resolve()
    assert located.cache_files
    assert located.cache_files[0].path == cache_data2.resolve()
    assert all("Extension Rules" not in item.relative_label for item in located.cache_files)

    # 3. 模拟标准 open() 触发 PermissionError（运行中 CEF3 占用），验证 Win32 共享只读兜底可提取 URL
    from silver_palace.gacha.collectors import cache_extractor as ce_mod

    enabled_profile = _enabled_api_profile(
        bundle.api_profile,
        log_paths=["SilverPalace/Saved/Logs/cef3.log"],
    ).model_copy(
        update={
            "cache_discovery": bundle.api_profile.cache_discovery,
        }
    )

    orig_open = Path.open

    def _deny_src_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if self.resolve() == cache_data2.resolve() and "r" in mode:
            raise PermissionError("simulated CEF3 share lock")
        return orig_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _deny_src_open)
    if sys.platform == "win32":
        extracted = extract_url_from_cache(
            enabled_profile,
            game_root=located.cache_target_path,
            temp_root=tmp_path / "tmp_cache",
            include_heuristics=False,
        )
        assert "LIVE_TOKEN_999" in extracted.auth_url
        assert "LIVE_TOKEN_999" not in extracted.redacted_url
        assert extracted.source_label.endswith("webcache_6613_1/Default/Cache/Cache_Data/data_2")
    else:
        assert callable(ce_mod._copy_readonly_shared_win32)

    # 4. 验证 Chromium Default/History SQLite 优先提取带 #/ 哈希路由的最新 SPA 链接
    import sqlite3

    history_db = game_root / "SilverPalace" / "Saved" / "webcache_6613_1" / "Default" / "History"
    con = sqlite3.connect(str(history_db))
    con.execute(
        "CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT, last_visit_time INTEGER)"
    )
    con.execute(
        "INSERT INTO urls (url, title, last_visit_time) VALUES (?, ?, ?)",
        ("https://gacha.silverpalace.test/index.html#/gacha?authkey=OLD_SPA_1", "旧记录", 100),
    )
    con.execute(
        "INSERT INTO urls (url, title, last_visit_time) VALUES (?, ?, ?)",
        ("https://gacha.silverpalace.test/index.html#/gacha?authkey=NEW_SPA_2026", "新记录", 200),
    )
    con.commit()
    con.close()

    spa_profile = enabled_profile.model_copy(
        update={
            "url_extraction": enabled_profile.url_extraction.model_copy(
                update={"url_pattern": r"https://[a-zA-Z0-9.-]+/index\.html#/gacha\?[^\s\"'<>]+"}
            )
        }
    )
    extracted_spa = extract_url_from_cache(
        spa_profile,
        game_root=located.cache_target_path,
        temp_root=tmp_path / "tmp_cache",
        include_heuristics=False,
    )
    assert extracted_spa.auth_url.endswith("#/gacha?authkey=NEW_SPA_2026")
    assert "NEW_SPA_2026" not in extracted_spa.redacted_url
    assert extracted_spa.source_label.endswith("webcache_6613_1/Default/History")


def test_proxy_collector_ca_parser_multipage_and_security_boundaries(tmp_path: Path) -> None:
    """2026-12-14 公测定向代理采集器测试：本机 CA、level 映射、Bearer 游标分页与白名单拦截。"""
    from silver_palace.gacha.collectors.proxy_collector import (
        ProxyCAManager,
        ProxyCollectorError,
        fetch_all_pages_with_bearer_token,
        mask_role_id,
        parse_silver_palace_gacha_rows,
        resolve_pool_type,
        timeoffset_seconds_to_iana_tz,
    )

    paths, _ = _load_bundle(tmp_path)
    bundle = load_config_bundle(paths)

    # 1. 每机独立 CA 与单域名 SAN 叶子证书生成
    ca_mgr = ProxyCAManager(tmp_path / "proxy_data")
    cert, _key, thumb = ca_mgr.ensure_ca()
    assert len(thumb) == 40
    assert cert.subject == cert.issuer
    leaf_pem, leaf_key = ca_mgr.build_leaf_cert_files("pd-release-cn-gacha.happyelement.com.cn")
    assert leaf_pem.is_file() and leaf_key.is_file()

    # 2. 真实公测 get_list 记录解析（含 level 0..4、同秒十连防重与词典 item_id 映射）
    assert timeoffset_seconds_to_iana_tz(28800) == "Etc/GMT-8"
    assert mask_role_id("100086420") == "10***20"
    assert resolve_pool_type("固定剧目", "1001") == "standard_drama"
    assert resolve_pool_type("固定独白", "1002") == "standard_monologue"
    assert resolve_pool_type("限时剧目", "2001") == "limited_drama"
    assert resolve_pool_type("限时独白", "3001") == "limited_monologue"
    assert resolve_pool_type("首演剧目", "4001") == "debut_drama"
    # 空卡池（无抽卡数据）仅凭 pool_id 也必须精确归类并显示中文正式名称，绝不误覆盖固定剧目
    empty_pt, empty_display, empty_recs = parse_silver_palace_gacha_rows(
        [],
        pool_id="1002",
        server_timezone="Etc/GMT-8",
        items_config=bundle.items,
        source_batch_id="proxy_empty_1002",
    )
    assert empty_pt == "standard_monologue"
    assert empty_display == "固定独白"
    assert empty_recs == []

    raw_newest_first = [
        {
            "pool_type_name": "固定剧目",
            "item_name": "灰姑娘",
            "item_type_name": "角色",
            "date": "2026-12-14 10:51:31",
            "level": 4,
        },
        {
            "pool_type_name": "固定剧目",
            "item_name": "阿芙",
            "item_type_name": "角色",
            "date": "2026-12-14 10:51:31",
            "level": 1,
        },
        {
            "pool_type_name": "固定剧目",
            "item_name": "银币之谜",
            "item_type_name": "动机",
            "date": "2026-12-14 10:51:31",
            "level": 0,
        },
    ]
    pt, display, records = parse_silver_palace_gacha_rows(
        raw_newest_first,
        pool_id="1001",
        server_timezone="Etc/GMT-8",
        items_config=bundle.items,
        source_batch_id="proxy_test",
    )
    assert pt == "standard_drama"
    assert display == "固定剧目"
    assert len(records) == 3
    # 翻转后按真实抽卡顺序从旧到新，seq_in_batch 严格递增 0, 1, 2
    assert [r.item_name for r in records] == ["银币之谜", "阿芙", "灰姑娘"]
    assert [r.seq_in_batch for r in records] == [0, 1, 2]
    assert [r.rarity for r in records] == [3, 4, 5]
    assert [r.is_rate_up for r in records] == [None, False, True]
    assert records[1].item_id == "char_alf"
    assert records[2].item_id == "char_ashley"

    # 3. 验证写入本地 SQLite 后再次重复导入 100% 精准去重
    db = Database(tmp_path / "proxy_dedup.db")
    try:
        acct = db.create_or_get_account("100086420")
        assert acct.id is not None
        r1 = db.insert_records(acct.id, records)
        r2 = db.insert_records(acct.id, records)
        assert r1.inserted_count == 3 and r1.skipped_count == 0
        assert r2.inserted_count == 0 and r2.skipped_count == 3
    finally:
        db.close()

    # 4. Bearer Token 多页游标自动翻页 + 非白名单主机严格拦截
    seen_auth: list[str] = []

    def _mock_get_list(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization", ""))
        page = request.url.params.get("page", "1")
        if page == "1":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "desc": "ok",
                    "data": {
                        "total_page": 2,
                        "next_cursor": "CUR_PAGE_2",
                        "log_data": raw_newest_first[:2],
                    },
                },
            )
        assert request.url.params.get("cursor") == "CUR_PAGE_2"
        return httpx.Response(
            200,
            json={
                "code": 0,
                "desc": "ok",
                "data": {
                    "total_page": 2,
                    "next_cursor": "",
                    "log_data": raw_newest_first[2:],
                },
            },
        )

    fetched_rows, total_pages = fetch_all_pages_with_bearer_token(
        host="pd-release-cn-gacha.happyelement.com.cn",
        list_path="/server/index.php/gacha/get_list",
        access_token="SECRET_BEARER_43",
        api_profile=bundle.api_profile,
        transport=httpx.MockTransport(_mock_get_list),
        sleep_fn=lambda _s: None,
    )
    assert total_pages == 2
    assert len(fetched_rows) == 3
    assert seen_auth == ["Bearer SECRET_BEARER_43", "Bearer SECRET_BEARER_43"]

    with pytest.raises(ProxyCollectorError, match="白名单"):
        fetch_all_pages_with_bearer_token(
            host="evil.attacker.invalid",
            list_path="/server/index.php/gacha/get_list",
            access_token="SECRET_BEARER_43",
            api_profile=bundle.api_profile,
            transport=httpx.MockTransport(_mock_get_list),
            sleep_fn=lambda _s: None,
        )

    # 5. HTTP 429 频控自动退避重试（解析 Retry-After、自适应降速、network_busy 恢复与耗尽报错）
    sleep_calls: list[float] = []
    progress_msgs: list[str] = []
    attempt_counter = {"p1": 0, "p2": 0}

    def _mock_rate_limited(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("page", "1")
        if page == "1":
            attempt_counter["p1"] += 1
            if attempt_counter["p1"] == 1:
                return httpx.Response(429, headers={"Retry-After": "2.5"})
            if attempt_counter["p1"] == 2:
                return httpx.Response(200, json={"code": -1, "desc": "network_busy"})
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "desc": "ok",
                    "data": {
                        "total_page": 2,
                        "next_cursor": "CUR_429_P2",
                        "log_data": raw_newest_first[:2],
                    },
                },
            )
        attempt_counter["p2"] += 1
        if attempt_counter["p2"] == 1:
            return httpx.Response(429)
        return httpx.Response(
            200,
            json={
                "code": 0,
                "desc": "ok",
                "data": {
                    "total_page": 2,
                    "next_cursor": "",
                    "log_data": raw_newest_first[2:],
                },
            },
        )

    recovered_rows, recovered_pages = fetch_all_pages_with_bearer_token(
        host="pd-release-cn-gacha.happyelement.com.cn",
        list_path="/server/index.php/gacha/get_list",
        access_token="SECRET_BEARER_43",
        api_profile=bundle.api_profile,
        transport=httpx.MockTransport(_mock_rate_limited),
        sleep_fn=sleep_calls.append,
        on_progress=progress_msgs.append,
        initial_delay_s=1.2,
    )
    assert recovered_pages == 2
    assert len(recovered_rows) == 3
    # 验证错峰等待、Retry-After=2.5s 与 429 后的自适应降速间隔均已生效
    assert sleep_calls[0] == pytest.approx(1.2)
    assert 2.5 in sleep_calls
    assert any(s >= 1.1 for s in sleep_calls[2:])
    assert any("HTTP 429" in msg for msg in progress_msgs)

    # 持续 429 耗尽重试后抛出清晰的中文可操作提示
    with pytest.raises(ProxyCollectorError, match="HTTP 429"):
        fetch_all_pages_with_bearer_token(
            host="pd-release-cn-gacha.happyelement.com.cn",
            list_path="/server/index.php/gacha/get_list",
            access_token="SECRET_BEARER_43",
            api_profile=bundle.api_profile,
            transport=httpx.MockTransport(lambda _req: httpx.Response(429)),
            sleep_fn=lambda _s: None,
            max_rate_limit_retries=2,
        )


def test_global_servers_multilingual_upstream_proxy_and_dual_launcher(tmp_path: Path) -> None:
    """v1.0.5 回归：国际服全大区域名/多语卡池/上游代理链式解析/双启动器定位与全量词典图标。"""
    from silver_palace.gacha.collectors.proxy_collector import (
        _parse_windows_upstream_proxy,
        fetch_all_pages_with_bearer_token,
        parse_silver_palace_gacha_rows,
        resolve_pool_type,
        resolve_region_and_server_tag,
    )

    repo_root = Path(__file__).resolve().parents[1]
    bundle = load_config_bundle(AppPaths.create(project_root=repo_root))

    # 1. 国服 + 国际服四大区白名单与链接正则匹配校验
    for host in (
        "pd-release-cn-gacha.happyelement.com.cn",
        "pd-release-asia-gacha.silverpalacegame.com",
        "pd-release-na-gacha.silverpalacegame.com",
        "pd-release-eu-gacha.silverpalacegame.com",
        "pd-release-hmt-gacha.silverpalacegame.com",
    ):
        assert host in bundle.api_profile.allowed_hosts
        url = (
            f"https://{host}/gacha/redirect"
            "?pool_id=4001&region=asia&ticket=GLOBAL_SECRET&sign=SIG_OK"
        )
        extracted = extract_authorized_url_from_text(url, bundle.api_profile)
        assert extracted is not None
        assert "GLOBAL_SECRET" not in extracted.redacted_url

    # 2. 区服与大区标签识别
    assert resolve_region_and_server_tag("cn", "pd-release-cn-gacha.happyelement.com.cn") == (
        "cn",
        "CN",
    )
    assert resolve_region_and_server_tag("asia", "pd-release-asia-gacha.silverpalacegame.com") == (
        "global",
        "ASIA",
    )
    assert resolve_region_and_server_tag("", "pd-release-na-gacha.silverpalacegame.com") == (
        "global",
        "NA",
    )
    assert resolve_region_and_server_tag("eu", "pd-release-eu-gacha.silverpalacegame.com") == (
        "global",
        "EU",
    )
    assert resolve_region_and_server_tag("hmt", "pd-release-hmt-gacha.silverpalacegame.com") == (
        "global",
        "HMT",
    )

    # 3. 多语言卡池名称 + 未知语种 pool_id 回退校验
    assert resolve_pool_type("Limited Drama", "2001") == "limited_drama"
    assert resolve_pool_type("Limited Monologue", "3001") == "limited_monologue"
    assert resolve_pool_type("Debut Drama", "4001") == "debut_drama"
    assert resolve_pool_type("Permanent Monologue", "1002") == "standard_monologue"
    assert resolve_pool_type("初演劇目", "4001") == "debut_drama"
    assert resolve_pool_type("Révélation Inconnue", "3001") == "limited_monologue"
    assert resolve_pool_type("Неизвестный баннер", "4001") == "debut_drama"

    # 4. 国际服英文/日文记录解析与 20 角色 / 71 动机全量词典及图标映射校验
    en_rows = [
        {
            "pool_type_name": "Limited Monologue",
            "item_name": "The Burning Stone Mystery",
            "item_type_name": "Motive",
            "date": "2026-12-21 00:30:00",
            "level": 4,
        },
        {
            "pool_type_name": "Limited Monologue",
            "item_name": "The Unrecognised Gear Mystery",
            "item_type_name": "Motive",
            "date": "2026-12-21 00:29:00",
            "level": 3,
        },
        {
            "pool_type_name": "Limited Drama",
            "item_name": "Tinsley",
            "item_type_name": "Character",
            "date": "2026-12-21 00:28:00",
            "level": 3,
        },
        {
            "pool_type_name": "Debut Drama",
            "item_name": "菲斯",
            "item_type_name": "角色",
            "date": "2026-12-21 00:27:00",
            "level": 1,
        },
        {
            "pool_type_name": "Debut Drama",
            "item_name": "法索",
            "item_type_name": "角色",
            "date": "2026-12-21 00:26:00",
            "level": 1,
        },
    ]
    _, _, parsed = parse_silver_palace_gacha_rows(
        en_rows,
        pool_id="3001",
        server_timezone="Etc/GMT-8",
        items_config=bundle.items,
        source_batch_id="global_asia_test",
    )
    mapped_ids = {rec.item_name: rec.item_id for rec in parsed}
    assert mapped_ids["The Burning Stone Mystery"] == "motive_12053001"
    assert mapped_ids["The Unrecognised Gear Mystery"] == "motive_12053003"
    assert mapped_ids["Tinsley"] == "char_tinsley"
    assert mapped_ids["菲斯"] == "char_feys"
    assert mapped_ids["法索"] == "char_firtho"

    # 校验国服实机高频名（石中流火之谜/隐秘齿轮之谜/考狄莱/蓝舌/咯噔队长/梭闪/劳伦）均有图标文件
    icons_dir = repo_root / "assets" / "icons"
    for live_name in (
        "石中流火之谜",
        "隐秘齿轮之谜",
        "考狄莱",
        "蓝舌",
        "咯噔队长",
        "梭闪",
        "劳伦",
        "摩戈",
        "汀思黎",
        "库拉蒂",
        "雷可司",
        "假真心之谜",
        "无声雨之谜",
        "功勋之谜",
        "宝匣之谜",
    ):
        matched_item = bundle.items.resolve_item(item_name=live_name)
        assert matched_item is not None, f"未命中实机词条：{live_name}"
        assert matched_item.icon_id is not None
        assert (icons_dir / matched_item.icon_id).is_file()

    # 5. 国际服亚服域名通过白名单校验完成分页拉取
    asia_rows, asia_pages = fetch_all_pages_with_bearer_token(
        host="pd-release-asia-gacha.silverpalacegame.com",
        list_path="/server/index.php/gacha/get_list",
        access_token="GLOBAL_BEARER_TOKEN",
        api_profile=bundle.api_profile,
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                json={
                    "code": 0,
                    "desc": "ok",
                    "data": {"total_page": 1, "next_cursor": "", "log_data": en_rows[:1]},
                },
            )
        ),
        sleep_fn=lambda _s: None,
    )
    assert asia_pages == 1
    assert len(asia_rows) == 1

    # 6. Windows 上游系统代理链式解析（含多协议写法、SOCKS 跳过与自回环拦截）
    assert _parse_windows_upstream_proxy(
        {"ProxyEnable": {"value": 1}, "ProxyServer": {"value": "127.0.0.1:7890"}},
        own_port=8564,
    ) == ("127.0.0.1", 7890)
    assert _parse_windows_upstream_proxy(
        {
            "ProxyEnable": {"value": 1},
            "ProxyServer": {"value": "http=127.0.0.1:7890;https=127.0.0.1:7891"},
        },
        own_port=8564,
    ) == ("127.0.0.1", 7891)
    assert (
        _parse_windows_upstream_proxy(
            {"ProxyEnable": {"value": 0}, "ProxyServer": {"value": "127.0.0.1:7890"}},
            own_port=8564,
        )
        is None
    )
    assert (
        _parse_windows_upstream_proxy(
            {"ProxyEnable": {"value": 1}, "ProxyServer": {"value": "127.0.0.1:8564"}},
            own_port=8564,
        )
        is None
    )
    assert (
        _parse_windows_upstream_proxy(
            {"ProxyEnable": {"value": 1}, "ProxyServer": {"value": "socks5://127.0.0.1:1080"}},
            own_port=8564,
        )
        is None
    )

    # 7. 双启动器（SilverPalaceLauncherCN + SilverPalaceLauncherGoogle）缓存探测与启动器进程过滤
    roaming = tmp_path / "roaming"
    cn_root = tmp_path / "GameCN"
    global_root = tmp_path / "GameGlobal"
    global_hist = global_root / "SilverPalace" / "Saved" / "webcache_6613" / "Default" / "History"
    global_hist.parent.mkdir(parents=True)
    global_hist.write_bytes(b"SQLite format 3\x00")
    cn_root.mkdir(parents=True)

    cn_bind = roaming / "SilverPalaceLauncherCN" / "game_install_binding.conf.dat"
    cn_bind.parent.mkdir(parents=True)
    cn_bind.write_text(json.dumps([{"SilverPalacerPath": str(cn_root), "version": 1}]), "utf-8")

    gl_bind = roaming / "SilverPalaceLauncherGoogle" / "game_install_binding.conf.dat"
    gl_bind.parent.mkdir(parents=True)
    gl_bind.write_text(json.dumps([{"SilverPalacerPath": str(global_root), "version": 1}]), "utf-8")

    launcher_exe = tmp_path / "SilverPalaceLauncherGlobal.exe"
    launcher_exe.write_bytes(b"MZ")
    loc = locate_game_cache_from_window(
        bundle.api_profile,
        window_provider=lambda: [
            VisibleWindowInfo(
                hwnd=9,
                pid=9999,
                title="SilverPalace Launcher",
                executable_path=launcher_exe,
            )
        ],
        launcher_binding_roots=[roaming],
    )
    assert loc is not None
    assert any(f.path.resolve() == global_hist.resolve() for f in loc.cache_files)
