"""包模块启动入口：`python -m silver_palace` 拉起维多利亚银金桌面端。"""

from __future__ import annotations

import sys

from silver_palace.app import launch_desktop_app


def main() -> int:
    """运行桌面端主程序。"""
    return launch_desktop_app(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
