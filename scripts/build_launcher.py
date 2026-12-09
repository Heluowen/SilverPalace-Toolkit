"""编译原生 C# 无黑窗安全隔离启动器 SilverPalace-Toolkit.exe（使用 Windows 内置 csc.exe）。"""

from __future__ import annotations

import argparse
import contextlib
import os
import subprocess
import sys
from pathlib import Path

from silver_palace.paths import AppPaths


def find_csc_compiler() -> Path:
    """定位 Windows 内置 .NET Framework C# 编译器 csc.exe（零硬编码盘符）。"""
    windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot")
    if not windir:
        raise FileNotFoundError("未找到 WINDIR 环境变量，无法定位 csc.exe。")

    base = Path(windir) / "Microsoft.NET"
    candidates = [
        base / "Framework64" / "v4.0.30319" / "csc.exe",
        base / "Framework" / "v4.0.30319" / "csc.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("未在系统目录找到 .NET Framework 4.x csc.exe。")


LAUNCHER_FILENAME = "SilverPalace-Toolkit.exe"


def build_launcher(output_path: Path | None = None) -> Path:
    """将 scripts/launcher/Launcher.cs 编译为原生无黑窗 SilverPalace-Toolkit.exe。"""
    if sys.platform != "win32":
        raise RuntimeError(f"原生 C# {LAUNCHER_FILENAME} 仅支持在 Windows 上编译。")

    paths = AppPaths.create()
    source_cs = paths.project_root / "scripts" / "launcher" / "Launcher.cs"
    if not source_cs.is_file():
        raise FileNotFoundError(f"缺少启动器源码：{source_cs}")

    target_exe = (
        output_path.resolve()
        if output_path is not None
        else (paths.project_root / LAUNCHER_FILENAME).resolve()
    )
    target_exe.parent.mkdir(parents=True, exist_ok=True)

    csc = find_csc_compiler()
    icon_ico = paths.bundled_assets_dir / "app_icon.ico"
    cmd = [
        str(csc),
        "/nologo",
        "/target:winexe",
        "/optimize+",
        "/platform:x64",
        "/codepage:65001",
        "/utf8output",
    ]
    if icon_ico.is_file():
        cmd.append(f"/win32icon:{icon_ico}")
    cmd.extend(
        [
            f"/out:{target_exe}",
            str(source_cs),
        ]
    )
    proc = subprocess.run(  # noqa: S603
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"编译 {LAUNCHER_FILENAME} 失败：\n{proc.stdout}\n{proc.stderr}")

    return target_exe


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(OSError, ValueError):
                reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=f"编译原生 C# 安全启动器 {LAUNCHER_FILENAME}")
    parser.add_argument("--output", type=Path, default=None, help=f"输出 {LAUNCHER_FILENAME} 路径")
    args = parser.parse_args(argv)
    out = build_launcher(args.output)
    print(f"原生安全启动器编译完成：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
