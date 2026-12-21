"""Windows 打包构建：C# 启动器 + PyInstaller (upx=False) + ZIP + Inno Setup + SHA256。"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

if __package__ in (None, ""):
    _repo_root = str(Path(__file__).resolve().parents[1])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from scripts.build_launcher import LAUNCHER_FILENAME, build_launcher
from silver_palace import APP_NAME, __version__
from silver_palace.paths import AppPaths


def sha256_file(path: Path) -> str:
    """流式计算文件的 SHA256 十六进制摘要。"""
    digest = hashlib.sha256()
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(65_536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def write_sha256sums(artifacts: list[Path], output_file: Path) -> Path:
    """生成标准 SHA256SUMS.txt（格式：<sha256>  <filename>）。"""
    lines = [f"{sha256_file(art)}  {art.name}" for art in sorted(artifacts, key=lambda p: p.name)]
    output_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return output_file


def verify_sha256sums(sums_file: Path) -> tuple[bool, list[str]]:
    """复算校验 SHA256SUMS.txt 中全部产物的哈希一致性。"""
    issues: list[str] = []
    base_dir = sums_file.parent
    for raw_line in sums_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 2:
            issues.append(f"非法哈希行：{line}")
            continue
        expected_hash, filename = parts
        target = base_dir / filename
        if not target.is_file():
            issues.append(f"缺少产物文件：{filename}")
            continue
        actual_hash = sha256_file(target)
        if actual_hash.lower() != expected_hash.lower():
            issues.append(f"哈希不匹配：{filename}（期望 {expected_hash}，实际 {actual_hash}）")
    return len(issues) == 0, issues


def _find_inno_setup_compiler() -> Path | None:
    candidates: list[Path] = []
    pf_x86 = os.environ.get("ProgramFiles(x86)")
    pf = os.environ.get("ProgramFiles")
    local_app_data = os.environ.get("LOCALAPPDATA")
    if pf_x86:
        candidates.append(Path(pf_x86) / "Inno Setup 6" / "ISCC.exe")
    if pf:
        candidates.append(Path(pf) / "Inno Setup 6" / "ISCC.exe")
    if local_app_data:
        candidates.append(Path(local_app_data) / "Programs" / "Inno Setup 6" / "ISCC.exe")
    found_in_path = shutil.which("ISCC") or shutil.which("iscc")
    if found_in_path:
        candidates.insert(0, Path(found_in_path))
    for path in candidates:
        if path.is_file():
            return path
    return None


def _pack_directory_to_zip(source_dir: Path, zip_path: Path) -> Path:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(source_dir.rglob("*")):
            if file_path.is_file():
                rel = file_path.relative_to(source_dir.parent).as_posix()
                zf.write(file_path, arcname=rel)
    return zip_path


def _configure_utf8_stdio() -> None:
    """在英文区域 Windows（默认 cp1252）管道中强制 UTF-8 输出，避免中文日志异常。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(OSError, ValueError):
                reconfigure(encoding="utf-8", errors="replace")


def build_release_artifacts(
    *,
    skip_installer: bool = False,
    require_installer: bool = False,
) -> list[Path]:
    """执行完整 v1.0 Windows 构建流水线（显式关闭 UPX，输出便携 ZIP、安装包与 SHA256SUMS）。"""
    paths = AppPaths.create()
    root = paths.project_root
    dist_dir = root / "dist"
    build_dir = root / "build"
    stage_dir = dist_dir / f"{APP_NAME}-v{__version__}-win64-portable"

    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    dist_dir.mkdir(parents=True, exist_ok=True)

    # 1. 编译原生 C# 无黑窗安全启动器至项目最外层根目录（方便本地直接双击启动）
    launcher_exe = build_launcher(root / LAUNCHER_FILENAME)
    # 清理旧版位于 dist/ 下的孤立启动器文件，避免脱离 app/ 与 .venv/ 误双击无目标
    stale_dist_launcher = dist_dir / LAUNCHER_FILENAME
    if stale_dist_launcher.is_file():
        stale_dist_launcher.unlink()

    # 2. 调用 PyInstaller 打包（P2-UI-04：显式 --noupx 关闭 UPX，绑定应用图标，排除 matplotlib 等）
    entry_script = root / "src" / "silver_palace" / "__main__.py"
    icon_ico = root / "assets" / "app_icon.ico"
    pyinstaller_cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--noupx",
        "--name",
        "SilverPalace",
        "--distpath",
        str(dist_dir / "_pyinstaller"),
        "--workpath",
        str(build_dir / "pyinstaller"),
        "--specpath",
        str(build_dir),
        "--add-data",
        f"{root / 'configs'};configs",
        "--add-data",
        f"{root / 'assets'};assets",
        "--exclude-module",
        "matplotlib",
        "--exclude-module",
        "tkinter",
        "--hidden-import",
        "win32com.client",
        "--hidden-import",
        "pythoncom",
        "--hidden-import",
        "win32timezone",
        "--hidden-import",
        "win32file",
        "--hidden-import",
        "win32security",
        "--hidden-import",
        "win32api",
        "--hidden-import",
        "win32con",
        "--hidden-import",
        "ntsecuritycon",
        "--hidden-import",
        "pywintypes",
    ]
    if icon_ico.is_file():
        pyinstaller_cmd.extend(["--icon", str(icon_ico)])
    pyinstaller_cmd.append(str(entry_script))
    proc = subprocess.run(pyinstaller_cmd, check=False)  # noqa: S603
    if proc.returncode != 0:
        raise RuntimeError(f"PyInstaller 打包失败（退出码 {proc.returncode}）。")

    pyinstaller_out = dist_dir / "_pyinstaller" / "SilverPalace"
    if not (pyinstaller_out / "SilverPalace.exe").is_file():
        raise RuntimeError("未生成预期的 SilverPalace.exe。")

    # 3. 组装便携发布目录：顶层 SilverPalace-Toolkit.exe + app/ 隔离目录 + LICENSE/README
    shutil.copytree(pyinstaller_out, stage_dir / "app")
    shutil.copy2(launcher_exe, stage_dir / LAUNCHER_FILENAME)
    for doc_name in ("LICENSE", "README.md"):
        doc_src = root / doc_name
        if doc_src.is_file():
            shutil.copy2(doc_src, stage_dir / doc_name)

    # 4. 打出便携 ZIP
    portable_zip = dist_dir / f"{APP_NAME}-v{__version__}-win64-portable.zip"
    _pack_directory_to_zip(stage_dir, portable_zip)
    release_files: list[Path] = [portable_zip]

    # 5. 如存在 Inno Setup 6，自动生成 Windows 安装向导 Setup.exe（卸载默认保留用户数据库）
    iss_file = root / "scripts" / "installer.iss"
    iscc = None if skip_installer else _find_inno_setup_compiler()
    if iscc is not None and iss_file.is_file():
        iscc_cmd = [
            str(iscc),
            f"/DMyAppVersion={__version__}",
            f"/DMySourceDir={stage_dir}",
            f"/DMyOutputDir={dist_dir}",
            str(iss_file),
        ]
        iscc_proc = subprocess.run(iscc_cmd, check=False)  # noqa: S603
        if iscc_proc.returncode != 0:
            raise RuntimeError(f"Inno Setup 编译失败（退出码 {iscc_proc.returncode}）。")
        setup_exe = dist_dir / f"{APP_NAME}-v{__version__}-win64-Setup.exe"
        if setup_exe.is_file():
            release_files.append(setup_exe)
    else:
        if require_installer:
            raise RuntimeError(
                "已启用 --require-installer，但未检测到 Inno Setup 6 (ISCC.exe) "
                "或 scripts/installer.iss。"
            )
        print("未检测到 Inno Setup 6 (ISCC.exe) 或已跳过安装包构建，已产出便携版 ZIP。")

    # 6. 生成并复算 SHA256SUMS.txt
    sums_file = write_sha256sums(release_files, dist_dir / "SHA256SUMS.txt")
    ok, issues = verify_sha256sums(sums_file)
    if not ok:
        raise RuntimeError(f"SHA256SUMS.txt 复算失败：{issues}")

    print(f"构建产物与校验文件生成完成：{[p.name for p in release_files]} + {sums_file.name}")
    return [*release_files, sums_file]


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="构建 SilverPalace-Toolkit Windows 发布产物")
    parser.add_argument(
        "--skip-installer",
        action="store_true",
        help=(
            "跳过 Inno Setup 安装包"
            "（仅构建 SilverPalace-Toolkit.exe、便携 ZIP 与 SHA256SUMS.txt）。"
        ),
    )
    parser.add_argument(
        "--require-installer",
        action="store_true",
        help="强制要求检测到 Inno Setup 6 并生成 Setup.exe（CI 发布门禁使用）。",
    )
    args = parser.parse_args(argv)
    build_release_artifacts(
        skip_installer=args.skip_installer,
        require_installer=args.require_installer,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
