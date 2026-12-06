"""Gate 3 无头 UI 冒烟与 DPI 缩放测试：6 大 Fluent 页面、QPainter 图表、双主题与 100%~200% 缩放。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtWidgets import QAbstractItemView

from silver_palace.app import create_main_window
from silver_palace.paths import AppPaths
from silver_palace.ui.scaling import (
    SUPPORTED_SCALE_FACTORS,
    apply_startup_scaling,
    load_bootstrap_settings,
    save_bootstrap_settings,
)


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
    """pytest-qt 无头冒烟：验证 v1.0 6 大独立页面切换、图表渲染、默认隐藏 UID 与数据闭环。"""
    paths = AppPaths.create(project_root=_repo_root(), data_dir=tmp_path / "ui_data")
    window = create_main_window(paths=paths, theme_mode="dark", scale_factor=1.0)
    qtbot.addWidget(window)
    window.show()
    qtbot.wait(30)

    # 1. 验证严格仅挂载 v1.0 6 大基础页面（零 v1.1/v1.2 页面依赖）且已加载应用图标
    assert not window.windowIcon().isNull()
    assert window.page_keys == (
        "dashboard",
        "analytics",
        "luck",
        "collector",
        "history",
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

    # 2. 逐一切换 6 大页面并验证无异常、零内存读取入口
    for route in window.page_keys:
        window.navigate_to(route)
        qtbot.wait(10)

    # 验证采集页默认关闭态（api_profile.enabled=False）、零内存读取入口，且纯离线缓存文件探测可用
    window.navigate_to("collector")
    assert window.collector_page.fetch_url_btn.isEnabled() is False
    assert window.collector_page.sync_cache_btn.isEnabled() is False
    assert "内存读取" not in window.collector_page.reserved_status_lbl.text()

    mock_cache = tmp_path / "mock_game" / "webCaches" / "Cache" / "Cache_Data" / "data_2"
    mock_cache.parent.mkdir(parents=True)
    mock_cache.write_bytes(b"mock_webview_cache_data")
    window.collector_page.cache_path_edit.setText(str(tmp_path / "mock_game"))
    assert window.collector_page.probe_cache_path_action() == 1

    # 3. 总览页一键导入演示数据 -> 跨页信号联动刷新
    window.navigate_to("dashboard")
    window.state.import_demo_records()
    qtbot.wait(20)
    assert window.state.current_summary.total_pulls == 10

    # 4. 破幕分析页：切换五池 Pivot、运行离线晶体规划器、抓取原生 QPainter 图表验证零报错
    window.navigate_to("analytics")
    window.analytics_page.select_pool("limited_drama")
    window.analytics_page.recalculate_plan()
    assert "精确概率" in window.analytics_page.plan_result_label.text()
    pie_px = window.analytics_page.pie_chart.grab()
    hist_px = window.analytics_page.hist_chart.grab()
    assert not pie_px.isNull() and pie_px.width() > 0
    assert not hist_px.isNull() and hist_px.width() > 0

    # 5. 欧非档案页：默认隐藏 UID、20,000 次重算不退化回 2,000，且雷达图与卷宗图渲染成功
    window.navigate_to("luck")
    assert window.luck_page.hide_uid_checkbox.isChecked() is True
    rep_20k = window.luck_page.refresh_luck(simulations=20_000, force=True)
    assert rep_20k is not None and rep_20k.simulations == 20_000
    assert "20,000" in window.luck_page.meta_lbl.text()
    dossier = window.luck_page.render_preview()
    assert dossier is not None
    assert dossier.uid_hidden is True
    assert dossier.width == 1080
    assert window.state.current_luck is not None
    assert window.state.current_luck.simulations == 20_000
    radar_px = window.luck_page.radar_chart.grab()
    assert not radar_px.isNull() and radar_px.width() > 0

    # 6. 手动补录 + 破幕明细页期数重算与原子一步撤销
    window.navigate_to("collector")
    window.collector_page.item_name_edit.setText("Cynthia II")
    assert window.collector_page.submit_manual_record() is True
    assert window.state.current_summary.total_pulls == 11

    window.navigate_to("history")
    assert window.history_page.table.rowCount() == 11
    window.history_page.recalculate_banners_action()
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

    window.close()


def test_module_cli_smoke_test_mode_exits_cleanly(tmp_path: Path) -> None:
    """验证 python -m silver_palace --smoke-test 完整启动-6页-演示数据-出图-安全退出闭环。"""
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


@pytest.mark.parametrize("scale_str", ["1.0", "1.25", "1.5", "2.0"])
def test_multi_dpi_scale_factors_offscreen_geometry_integrity(
    tmp_path: Path,
    scale_str: str,
) -> None:
    """P2-UI-03：独立子进程实测 100% / 125% / 150% / 200% QT_SCALE_FACTOR 下 6 页几何完好无坍塌。"""
    probe_code = """
import sys
from pathlib import Path
from PySide6.QtWidgets import QApplication
from PySide6.QtWidgets import QAbstractItemView

from silver_palace.app import create_main_window
from silver_palace.paths import AppPaths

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
