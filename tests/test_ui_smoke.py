"""Gate 3 无头 UI 冒烟与 DPI 缩放测试：8 大 Fluent 页面、QPainter 图表、双主题与 100%~200% 缩放。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QAbstractItemView, QLabel

from silver_palace.app import create_main_window
from silver_palace.gacha.collectors.window_locator import VisibleWindowInfo
from silver_palace.models.schema import GachaRecordInput
from silver_palace.paths import AppPaths
from silver_palace.ui.safe_text import SafeInfoBar
from silver_palace.ui.scaling import (
    SUPPORTED_SCALE_FACTORS,
    apply_startup_scaling,
    load_bootstrap_settings,
    save_bootstrap_settings,
)
from silver_palace.ui.win_icon import configure_windows_app_user_model_id, load_app_qicon
from silver_palace.updater import ReleaseAsset, UpdateCheckResult


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def test_startup_scaling_bootstrap_roundtrip_and_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-UI-03：验证启动前 QT_SCALE_FACTOR 持久化读写与环境变量注入。"""
    paths = AppPaths.create(project_root=_repo_root(), data_dir=tmp_path / "data")
    monkeypatch.delenv("QT_SCALE_FACTOR", raising=False)

    default_cfg = load_bootstrap_settings(paths)
    assert default_cfg.scale_factor == 1.0
    assert default_cfg.theme == "dark"

    for factor in SUPPORTED_SCALE_FACTORS:
        saved = save_bootstrap_settings(paths, scale_factor=factor, theme="light")
        assert saved.scale_factor == factor
        assert saved.theme == "light"
        applied = apply_startup_scaling(paths, force_env=True)
        assert applied.scale_factor == factor
        assert float(os.environ["QT_SCALE_FACTOR"]) == pytest.approx(factor)


def test_main_window_six_pages_smoke_and_end_to_end_flows(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """pytest-qt 无头冒烟：验证 8 大独立页面切换、图表渲染、默认隐藏 UID 与数据闭环。"""
    paths = AppPaths.create(project_root=_repo_root(), data_dir=tmp_path / "ui_data")
    window = create_main_window(paths=paths, theme_mode="dark", scale_factor=1.0)
    qtbot.addWidget(window)
    window.show()
    qtbot.wait(30)

    # 1. 验证挂载全部 8 大功能页面（含 v1.1 图鉴百科与体力日程）且已加载应用图标与动态背景
    assert not window.windowIcon().isNull()
    assert window.ambient_bg is not None
    bg_px = window.ambient_bg.grab()
    assert not bg_px.isNull() and bg_px.width() > 0 and bg_px.height() > 0
    assert window.page_keys == (
        "dashboard",
        "analytics",
        "luck",
        "collector",
        "history",
        "codex",
        "schedule",
        "settings",
    )

    # 验证设置上方的一键黑白主题切换快捷键可即时切换主题并同步设置页下拉框
    assert str(window.state.theme_mode) == "dark"
    window.toggle_theme()
    qtbot.wait(15)
    assert str(window.state.theme_mode) == "light"
    assert window.settings_page.theme_combo.currentData() == "light"
    window.toggle_theme()
    qtbot.wait(15)
    assert str(window.state.theme_mode) == "dark"
    assert window.settings_page.theme_combo.currentData() == "dark"

    # 2. 逐一切换 8 大页面并验证无异常、零内存读取入口
    for route in window.page_keys:
        window.navigate_to(route)
        qtbot.wait(10)

    # R1：验证主窗口全部 QLabel 与 SafeInfoBar 均锁定 PlainText，且已移除 UI 预览数据提示横幅
    for lbl in window.findChildren(QLabel):
        assert lbl.textFormat() == Qt.TextFormat.PlainText
        assert "预览数据" not in lbl.text()
    safe_bar = SafeInfoBar.warning(
        title="<b>HTML</b>",
        content='<img src="file:///C:/nonexistent.png">测试',
        parent=window,
        duration=100,
    )
    assert safe_bar.titleLabel.textFormat() == Qt.TextFormat.PlainText
    assert safe_bar.contentLabel.textFormat() == Qt.TextFormat.PlainText
    safe_bar.close()

    # R6：剪贴板自动识别默认关闭，需用户主动勾选
    assert window.collector_page.auto_clipboard_checkbox.isChecked() is False

    # 验证采集页公测已开启态（api_profile.enabled=True）、定向代理按钮就绪、零内存读取入口，
    # 且严格保持顺序：代理与链接同步（第一）-> 手动补录（中间）-> 导入/导出 JSON（最后）
    window.navigate_to("collector")
    qtbot.wait(20)
    assert window.collector_page.proxy_start_btn.isEnabled() is True
    assert window.collector_page.proxy_stop_import_btn.isEnabled() is False
    assert window.collector_page.fetch_url_btn.isEnabled() is True
    assert window.collector_page.sync_cache_btn.isEnabled() is True
    assert "内存读取" not in window.collector_page.reserved_status_lbl.text()
    assert (
        window.collector_page.http_sync_card.y()
        < window.collector_page.manual_card.y()
        < window.collector_page.file_io_card.y()
    )

    mock_cache = tmp_path / "mock_game" / "webCaches" / "Cache" / "Cache_Data" / "data_2"
    mock_cache.parent.mkdir(parents=True)
    mock_cache.write_bytes(b"mock_webview_cache_data")
    mock_exe = tmp_path / "mock_game" / "SilverPalace.exe"
    mock_exe.write_bytes(b"MZ")
    located = window.collector_page.auto_locate_game_action(
        window_provider=lambda: [
            VisibleWindowInfo(hwnd=88, pid=77777, title="白银之城", executable_path=mock_exe)
        ]
    )
    assert located is not None
    assert len(located.cache_files) == 1
    assert Path(window.collector_page.cache_path_edit.text()).resolve() == (
        (tmp_path / "mock_game").resolve()
    )
    assert window.collector_page.probe_cache_path_action() == 1

    # 验证剪贴板白名单链接识别、脱敏展示与静默防重机制
    clip_url = (
        "https://pd-release-cn-gacha.happyelement.com.cn/gacha/redirect"
        "?pool_id=1001&ticket=CLIP_SECRET_777&sign=TEST_SIGN"
    )
    assert (
        window.collector_page.detect_clipboard_url_action(silent=False, clipboard_text=clip_url)
        is True
    )
    assert window.collector_page.auth_url_edit.text() == clip_url
    assert "CLIP_SECRET_777" not in window.collector_page.progress_lbl.text()
    # 相同剪贴板内容在切回窗口静默检测时不重复弹窗
    assert (
        window.collector_page.detect_clipboard_url_action(silent=True, clipboard_text=clip_url)
        is False
    )
    assert (
        window.collector_page.detect_clipboard_url_action(
            silent=False, clipboard_text="普通非链接文本"
        )
        is False
    )

    # 3. 总览页一键导入演示数据 -> 跨页信号联动刷新
    window.navigate_to("dashboard")
    window.state.import_demo_records()
    qtbot.wait(20)
    assert window.state.current_summary.total_pulls == 10

    # 4. 破幕分析页：切换五池 Pivot、运行离线晶体规划器、抓取原生 QPainter 图表验证零报错
    window.navigate_to("analytics")
    window.analytics_page.select_pool("limited_drama")
    window.analytics_page.recalculate_plan()
    assert "达成概率" in window.analytics_page.plan_result_label.text()
    pie_px = window.analytics_page.pie_chart.grab()
    hist_px = window.analytics_page.hist_chart.grab()
    assert not pie_px.isNull() and pie_px.width() > 0
    assert not hist_px.isNull() and hist_px.width() > 0

    # 5. 欧非档案页：默认隐藏 UID、20,000 次重算不退化回 2,000，且雷达图与卷宗图渲染成功
    window.navigate_to("luck")
    assert window.luck_page.hide_uid_checkbox.isChecked() is True
    rep_20k = window.luck_page.refresh_luck(simulations=20_000, force=True)
    assert rep_20k is not None and rep_20k.simulations == 20_000
    assert "娱乐参考" in window.luck_page.meta_lbl.text()
    dossier = window.luck_page.render_preview()
    assert dossier is not None
    assert dossier.uid_hidden is True
    assert dossier.width == 1080
    assert window.state.current_luck is not None
    assert window.state.current_luck.simulations == 20_000
    radar_px = window.luck_page.radar_chart.grab()
    assert not radar_px.isNull() and radar_px.width() > 0
    # 验证窄宽下五维雷达图安全缩放防右侧标签裁切
    window.luck_page.radar_chart.resize(340, 276)
    narrow_radar_px = window.luck_page.radar_chart.grab()
    assert (
        not narrow_radar_px.isNull() and int(narrow_radar_px.deviceIndependentSize().width()) == 340
    )

    # 6. 手动补录 + 新手池快速补录预警与一步撤销 + 破幕明细页勾选多选批量修改与删除
    window.navigate_to("collector")
    window.collector_page.item_name_edit.setText("Cynthia II")
    assert window.collector_page.submit_manual_record() is True
    assert window.state.current_summary.total_pulls == 11

    # 新手池快速补录：演示已有 5 抽，先补 35 抽触发预警，再补 10 抽满 50 抽隐藏，最后撤销还原
    assert (
        window.collector_page.submit_debut_backfill(
            total_pulls=35,
            five_star_name=None,
            four_star_count=3,
            pulled_at="2026-12-15T12:00:00Z",
        )
        == 35
    )
    assert window.dashboard_page._debut_notice_banner.isHidden() is False
    assert window.collector_page._debut_notice_banner.isHidden() is False
    assert (
        window.collector_page.submit_debut_backfill(
            total_pulls=10,
            five_star_name="馨西亚二世",
            five_star_pull_index=10,
            four_star_count=1,
            pulled_at="2026-12-16T00:10:00Z",
            is_estimated_pity=True,
        )
        == 10
    )
    assert window.state.current_summary.pools["debut_drama"].total_pulls == 50
    assert window.dashboard_page._debut_notice_banner.isHidden() is True
    assert window.collector_page._debut_notice_banner.isHidden() is True
    assert window.history_page.undo_last_action() is True
    assert window.history_page.undo_last_action() is True
    assert window.state.current_summary.total_pulls == 11

    window.navigate_to("history")
    assert window.history_page.table.rowCount() == 11
    # 验证历史数据库表格每一行「物品名称」均挂载对应角色/物品图标
    for row_idx in range(window.history_page.table.rowCount()):
        name_cell = window.history_page.table.item(row_idx, window.history_page._COL_NAME)
        assert name_cell is not None and not name_cell.icon().isNull()
    window.history_page.recalculate_banners_action()
    assert window.history_page.undo_last_action() is True
    assert window.state.current_summary.total_pulls == 10

    # 验证多选勾选栏：全选 / 反选 / 关键词搜索 / 单行勾选计数联动
    assert window.history_page.select_all_visible() == 10
    assert "已勾选 10 条" in window.history_page.selected_badge_lbl.text()
    assert window.history_page.invert_visible_selection() == 0
    window.history_page.search_edit.setText("银币")
    assert window.history_page.table.rowCount() == 2
    window.history_page.search_edit.clear()
    assert window.history_page.table.rowCount() == 10

    # 勾选前 2 条记录执行批量修改 -> 校验自动手工保护 -> 原子撤销还原
    window.history_page.set_row_checked(0, True)
    window.history_page.set_row_checked(1, True)
    target_ids = window.history_page.checked_record_ids()
    assert len(target_ids) == 2
    assert "批量修改 (2)" in window.history_page.batch_edit_btn.text()
    assert "批量删除 (2)" in window.history_page.batch_delete_btn.text()

    changed = window.history_page.apply_batch_edit(
        target_ids, {"item_name": "灰姑娘", "item_id": "char_ashley", "rarity": 5}
    )
    assert changed == 2
    assert window.state.current_account is not None and window.state.current_account.id is not None
    edited_rows = window.state.db.get_records_by_ids(window.state.current_account.id, target_ids)
    assert all(r.item_name == "灰姑娘" and r.is_manual_override for r in edited_rows)
    assert window.history_page.undo_last_action() is True

    # 再次勾选 2 条执行批量删除 -> 10 条变 8 条 -> 原子一步撤销恢复 10 条
    window.history_page.set_row_checked(0, True)
    window.history_page.set_row_checked(1, True)
    del_ids = window.history_page.checked_record_ids()
    assert window.history_page.apply_batch_delete(del_ids) == 2
    assert window.state.current_summary.total_pulls == 8
    assert window.history_page.undo_last_action() is True
    assert window.state.current_summary.total_pulls == 10

    # 7. 设置页：规则表严格只读、深/浅主题切换、新建/切换账号清空旧长图缓存防串台、热备份与保存缩放
    window.navigate_to("settings")
    assert (
        window.settings_page.rules_table.editTriggers()
        == QAbstractItemView.EditTrigger.NoEditTriggers
    )
    window.state.set_theme("light")
    qtbot.wait(15)
    assert not window.analytics_page.pie_chart.grab().isNull()
    assert not window.analytics_page.hist_chart.grab().isNull()
    assert not window.luck_page.radar_chart.grab().isNull()
    window.state.set_theme("dark")

    window.settings_page.uid_edit.setText("20261214")
    window.settings_page.nickname_edit.setText("公测侦探")
    assert window.settings_page.create_account_action() is True
    # 切换至新账号后，上一账号的卷宗长图缓存必须已清空，严禁跨账号导出串台
    assert window.luck_page.last_dossier is None

    backup_file = window.settings_page.backup_now_action()
    assert backup_file is not None and backup_file.is_file()

    # 验证内置 GitHub 更新卡片：默认禁用立即更新，收到新 Release 信号后自动解锁升级按钮
    assert window.settings_page.apply_update_btn.isEnabled() is False
    window.settings_page.apply_update_check_result(
        UpdateCheckResult(
            current_version="0.1.0",
            latest_version="v0.2.0",
            has_update=True,
            update_channel="release",
            release_url="https://github.com/Heluowen/SilverPalace-Toolkit/releases/tag/v0.2.0",
            release_notes="新版本说明",
            published_at="2026-12-15T00:00:00Z",
            installer_asset=ReleaseAsset(
                name="SilverPalace-Toolkit-v0.2.0-win64-Setup.exe",
                download_url="https://github.com/Heluowen/SilverPalace-Toolkit/releases/download/v0.2.0/Setup.exe",
                size_bytes=1024,
            ),
            portable_asset=None,
            checksums_asset=ReleaseAsset(
                name="SHA256SUMS.txt",
                download_url="https://github.com/Heluowen/SilverPalace-Toolkit/releases/download/v0.2.0/SHA256SUMS.txt",
                size_bytes=128,
            ),
            local_commit=None,
            remote_commit=None,
            remote_commit_message=None,
            is_git_checkout=False,
            summary_text="发现新版本 v0.2.0",
        )
    )
    assert window.settings_page.apply_update_btn.isEnabled() is True
    assert "v0.2.0" in window.settings_page.apply_update_btn.text()

    window.close()


def test_module_cli_smoke_test_mode_exits_cleanly(tmp_path: Path) -> None:
    """验证 python -m silver_palace --smoke-test 完整启动-8页-演示数据-出图-安全退出闭环。"""
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["SILVER_PALACE_DATA_DIR"] = str(tmp_path / "cli_smoke_data")
    proc = subprocess.run(
        [sys.executable, "-m", "silver_palace", "--smoke-test"],
        cwd=str(_repo_root()),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


def test_windows_taskbar_app_id_and_multi_size_icon_loader(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """验证 Windows AppUserModelID 注册与多尺寸 .ico/.png 图标加载有效。"""
    _ = qtbot
    paths = AppPaths.create(project_root=_repo_root(), data_dir=tmp_path / "ico_data")
    icon = load_app_qicon(paths)
    assert not icon.isNull()
    assert len(icon.availableSizes()) >= 1
    if sys.platform == "win32":
        assert configure_windows_app_user_model_id() is True


@pytest.mark.parametrize("scale_str", ["1.0", "1.25", "1.5", "2.0"])
def test_multi_dpi_scale_factors_offscreen_geometry_integrity(
    tmp_path: Path,
    scale_str: str,
) -> None:
    """P2-UI-03：独立子进程实测 100% / 125% / 150% / 200% QT_SCALE_FACTOR 下 8 页几何完好无坍塌。"""
    probe_code = """
import sys
from pathlib import Path
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QAbstractItemView, QLabel

from silver_palace.app import create_main_window
from silver_palace.gacha.collectors.window_locator import VisibleWindowInfo
from silver_palace.models.schema import GachaRecordInput
from silver_palace.paths import AppPaths
from silver_palace.ui.safe_text import SafeInfoBar

app = QApplication(sys.argv)
paths = AppPaths.create(project_root=Path(sys.argv[1]), data_dir=Path(sys.argv[2]))
win = create_main_window(paths=paths, theme_mode="dark", scale_factor=float(sys.argv[3]))
win.show()
win.state.import_demo_records()
app.processEvents()

for route in win.page_keys:
    win.navigate_to(route)
    app.processEvents()
    page = win._pages[route]
    assert page.width() > 200 and page.height() > 200, f"{route}: {page.size()}"
    snap = page.grab()
    assert not snap.isNull() and snap.width() > 0 and snap.height() > 0

win.close()
print("DPI_OK", sys.argv[3])
"""
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["QT_SCALE_FACTOR"] = scale_str

    proc = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-c",
            probe_code,
            str(_repo_root()),
            str(tmp_path / f"dpi_{scale_str}"),
            scale_str,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, (
        f"DPI={scale_str} 失败:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    )
    assert f"DPI_OK {scale_str}" in proc.stdout


def test_limited_gold_stats_dashboard_and_analytics_filter(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """验证总览限定角色/武器金双 KPI 卡、分析页真大保底 75 抽展示及「仅看限定 UP 金」筛选。"""
    paths = AppPaths.create(project_root=_repo_root(), data_dir=tmp_path / "limited_ui_data")
    window = create_main_window(paths=paths, theme_mode="dark", scale_factor=1.0)
    qtbot.addWidget(window)
    window.show()

    acct = window.state.db.create_or_get_account("900000075", nickname="限定金测试号")
    assert acct.id is not None

    records: list[GachaRecordInput] = []
    # 限时独白（限定武器池）：第 15 抽歪常驻五星，第 75 抽出限定 UP 武器
    for idx in range(1, 76):
        if idx == 15:
            rarity, is_up, name = 5, False, "常驻武器·星霜"
        elif idx == 75:
            rarity, is_up, name = 5, True, "限定武器·银辉"
        else:
            rarity, is_up, name = 3, False, "普通动机"
        records.append(
            GachaRecordInput(
                remote_id=f"lm_{idx}",
                pool_type="limited_monologue",
                item_name=name,
                item_type="motive",
                rarity=rarity,  # type: ignore[arg-type]
                is_rate_up=is_up,
                pulled_at="2026-12-16T12:00:00Z",
                source_order=idx,
                seq_in_batch=idx,
            )
        )
    # 限时剧目（限定角色池）：第 45 抽出限定 UP 角色
    for idx in range(1, 46):
        rarity, is_up, name = (5, True, "限定角色·亚瑟") if idx == 45 else (3, False, "普通动机")
        records.append(
            GachaRecordInput(
                remote_id=f"ld_{idx}",
                pool_type="limited_drama",
                item_name=name,
                item_type="character" if rarity == 5 else "motive",
                rarity=rarity,  # type: ignore[arg-type]
                is_rate_up=is_up,
                pulled_at="2026-12-16T13:00:00Z",
                source_order=idx,
                seq_in_batch=idx,
            )
        )

    window.state.db.insert_records(acct.id, records)
    window.state.select_account(acct.id)
    qtbot.wait(30)

    # 1. 总览页限定角色金 & 限定武器金专属 KPI 卡
    window.navigate_to("dashboard")
    qtbot.wait(15)
    assert window.dashboard_page._kpi_limited_char._value_lbl.text() == "1 金"
    assert "均抽 45.0 抽" in window.dashboard_page._kpi_limited_char._sub_lbl.text()
    assert window.dashboard_page._kpi_limited_weapon._value_lbl.text() == "1 金"
    assert "均抽 75.0 抽" in window.dashboard_page._kpi_limited_weapon._sub_lbl.text()
    assert "歪常驻 1" in window.dashboard_page._kpi_limited_weapon._sub_lbl.text()

    # 2. 破幕分析页切换到限时独白：确认 75 抽 (距上金 60) + 常驻不重置标签 + 筛选开关生效
    window.navigate_to("analytics")
    window.analytics_page.select_pool("limited_monologue")
    qtbot.wait(20)
    assert window.analytics_page._limited_stats_card.isHidden() is False
    summary_text = window.analytics_page.limited_summary_lbl.text()
    assert "限定均抽：75.0 抽" in summary_text
    assert "中途歪常驻：1 个" in summary_text

    seq_texts = [lbl.text() for lbl in window.analytics_page._sequence_bar.findChildren(QLabel)]
    assert any("75 抽 (距上金 60)" in t for t in seq_texts)
    assert any("[常驻·不重置]" in t for t in seq_texts)

    # 开启「仅看限定 UP 金」：滤除常驻并保留限定 UP 武器（直方图落入 65-80 档而非 49-64）
    assert [c for _, c, _ in window.analytics_page.hist_chart._bins] == [1, 0, 0, 0, 1]
    window.analytics_page.only_rate_up_chk.setChecked(True)
    qtbot.wait(20)
    seq_texts_up = [lbl.text() for lbl in window.analytics_page._sequence_bar.findChildren(QLabel)]
    assert any("75 抽 (距上金 60)" in t for t in seq_texts_up)
    assert not any("[常驻·不重置]" in t for t in seq_texts_up)
    assert window.analytics_page.hist_chart._only_rate_up is True
    assert [c for _, c, _ in window.analytics_page.hist_chart._bins] == [0, 0, 0, 0, 1]

    # 切换到常驻池后，限定金专项卡自动隐藏
    window.analytics_page.select_pool("standard_drama")
    qtbot.wait(15)
    assert window.analytics_page._limited_stats_card.isHidden() is True

    # 确认动态新增的序列条与限定统计标签仍全部锁定 PlainText（R1）
    for lbl in window.analytics_page.findChildren(QLabel):
        assert lbl.textFormat() == Qt.TextFormat.PlainText

    window.close()
