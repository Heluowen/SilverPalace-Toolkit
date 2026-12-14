"""桌面应用启动入口：严格在构造 QApplication 前读取缩放配置并注入 QT_SCALE_FACTOR。"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

from PySide6.QtWidgets import QApplication

from silver_palace import APP_NAME
from silver_palace.config_loader import ConfigValidationError, load_config_bundle
from silver_palace.gacha.collectors.proxy_collector import restore_stale_proxy_if_needed
from silver_palace.models.database import Database
from silver_palace.models.migrations import DatabaseMigrationError, FutureSchemaVersionError
from silver_palace.paths import AppPaths, PathSecurityError, ensure_user_dirs
from silver_palace.ui.main_window import MainWindow
from silver_palace.ui.safe_text import show_plain_critical
from silver_palace.ui.scaling import ThemeMode, apply_startup_scaling
from silver_palace.ui.state import AppState
from silver_palace.ui.theme import apply_fluent_theme
from silver_palace.ui.win_icon import configure_windows_app_user_model_id, load_app_qicon


def create_main_window(
    *,
    paths: AppPaths,
    theme_mode: str = "dark",
    scale_factor: float = 1.0,
) -> MainWindow:
    """构建完整就绪的 MainWindow 实例（供正式启动与 pytest-qt 无头冒烟共用）。"""
    ensure_user_dirs(paths, apply_dacl=True)
    restore_stale_proxy_if_needed(paths.data_dir)
    bundle = load_config_bundle(paths, verify_content_hash=True)
    db = Database(paths.db_path, backups_dir=paths.backups_dir)

    effective_theme: ThemeMode = "light" if theme_mode == "light" else "dark"
    apply_fluent_theme(effective_theme)
    state = AppState(
        paths=paths,
        db=db,
        bundle=bundle,
        theme_mode=effective_theme,
        scale_factor=scale_factor,
    )
    return MainWindow(state)


def launch_desktop_app(
    argv: Sequence[str] | None = None,
    *,
    project_root: Path | None = None,
    data_dir: Path | None = None,
) -> int:
    """启动桌面端主程序：严格遵循「QT_SCALE_FACTOR -> QApplication -> MainWindow」顺序。"""
    try:
        paths = AppPaths.create(project_root=project_root, data_dir=data_dir)
        ensure_user_dirs(paths, apply_dacl=True)
        # P2-UI-03：必须在创建 QApplication 实例之前注入 QT_SCALE_FACTOR
        bootstrap = apply_startup_scaling(paths)
    except PathSecurityError as exc:
        print(f"[{APP_NAME}] 安全启动拦截：{exc}", file=sys.stderr)
        return 2

    # Windows 任务栏独立分组声明：必须在构造 QApplication 前注册 AppUserModelID
    configure_windows_app_user_model_id()

    qt_args = list(argv) if argv is not None else list(sys.argv)
    smoke_test = "--smoke-test" in qt_args
    filtered_qt_args = [arg for arg in qt_args if arg != "--smoke-test"]

    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication(filtered_qt_args)
    app.setApplicationName(APP_NAME)
    app_icon = load_app_qicon(paths)
    if not app_icon.isNull():
        app.setWindowIcon(app_icon)

    try:
        window = create_main_window(
            paths=paths,
            theme_mode=bootstrap.theme,
            scale_factor=bootstrap.scale_factor,
        )
    except FutureSchemaVersionError as exc:
        if smoke_test:
            print(f"[{APP_NAME}] 数据库版本过高：{exc}", file=sys.stderr)
        else:
            show_plain_critical(None, f"{APP_NAME} — 数据库版本过高", str(exc))
        return 3
    except (ConfigValidationError, DatabaseMigrationError, RuntimeError) as exc:
        if smoke_test:
            print(f"[{APP_NAME}] 启动校验失败：{exc}", file=sys.stderr)
        else:
            show_plain_critical(None, f"{APP_NAME} — 启动校验失败", str(exc))
        return 4

    if smoke_test:
        # 冻结态 / CI 离线全流程冒烟：遍历 6 页、导入演示数据、模拟欧非与渲染长图后安全退出
        try:
            window.show()
            app.processEvents()
            window.state.import_demo_records()
            for route_key in window.page_keys:
                window.navigate_to(route_key)
                app.processEvents()
            report = window.luck_page.refresh_luck(simulations=2_000)
            dossier = window.luck_page.render_preview()
            if report is None or dossier is None:
                raise RuntimeError("烟测未能生成欧非报告或破幕卷宗长图。")
            window.close()
            app.processEvents()
        except Exception as exc:
            print(f"[{APP_NAME}] smoke-test 失败：{exc}", file=sys.stderr)
            return 5
        return 0

    window.show()
    return int(app.exec())
