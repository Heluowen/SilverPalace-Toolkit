"""内置 GitHub 更新程序测试：版本比较、域名白名单、SHA-256 强制校验、便携包防穿越与 Git 同步。"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import zipfile
from pathlib import Path

import httpx
import pytest

from silver_palace.paths import AppPaths
from silver_palace.updater import (
    ReleaseAsset,
    UpdateError,
    UpdateSecurityError,
    apply_update_result,
    check_github_updates,
    download_and_verify_release_asset,
    is_newer_version,
    parse_sha256sums,
    stage_portable_zip_update,
    sync_git_workspace,
    validate_github_url,
)


def test_semver_comparison_and_github_url_security_guards() -> None:
    assert is_newer_version("0.1.0", "v0.2.0") is True
    assert is_newer_version("0.1.0", "0.1.1") is True
    assert is_newer_version("0.2.0-beta.1", "0.2.0") is True
    assert is_newer_version("0.2.0", "v0.2.0") is False
    assert is_newer_version("0.2.0", "v0.1.9") is False
    assert is_newer_version("0.1.0", "not-a-version") is False

    assert validate_github_url("https://api.github.com/repos/Heluowen/SilverPalace-Toolkit")
    assert validate_github_url("https://objects.githubusercontent.com/release/a.exe")

    for bad_url in (
        "http://api.github.com/repos/a/b",
        "https://evil.example.com/SilverPalace-Setup.exe",
        "https://github.com:8443/a/b",
        "https://user:pass@github.com/a/b",
        "",
    ):
        with pytest.raises(UpdateSecurityError):
            validate_github_url(bad_url)

    parsed = parse_sha256sums(
        f"{'a' * 64}  SilverPalace-Toolkit-v0.2.0-win64-Setup.exe\n"
        f"{'b' * 64} *SilverPalace-Toolkit-v0.2.0-win64-portable.zip\n"
    )
    assert parsed["SilverPalace-Toolkit-v0.2.0-win64-Setup.exe"] == "a" * 64
    assert parsed["SilverPalace-Toolkit-v0.2.0-win64-portable.zip"] == "b" * 64


def test_check_release_download_sha256_verify_and_tamper_rejection(tmp_path: Path) -> None:
    """验证检查新 Release、302 白名单重定向下载、SHA-256 校验通过以及篡改/恶意重定向拦截。"""
    setup_bytes = b"MOCK_VERIFIED_SETUP_BINARY_CONTENT_V020"
    setup_sha = hashlib.sha256(setup_bytes).hexdigest()
    sums_text = f"{setup_sha}  SilverPalace-Toolkit-v0.2.0-win64-Setup.exe\n"

    def _mock_github(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com" and request.url.path.endswith("/releases/latest"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v0.2.0",
                    "html_url": "https://github.com/Heluowen/SilverPalace-Toolkit/releases/tag/v0.2.0",
                    "body": "新增动态液银背景与极夜杂志战报图",
                    "published_at": "2026-12-15T08:00:00Z",
                    "assets": [
                        {
                            "name": "SilverPalace-Toolkit-v0.2.0-win64-Setup.exe",
                            "browser_download_url": (
                                "https://github.com/Heluowen/SilverPalace-Toolkit/"
                                "releases/download/v0.2.0/SilverPalace-Toolkit-v0.2.0-win64-Setup.exe"
                            ),
                            "size": len(setup_bytes),
                        },
                        {
                            "name": "SHA256SUMS.txt",
                            "browser_download_url": (
                                "https://github.com/Heluowen/SilverPalace-Toolkit/"
                                "releases/download/v0.2.0/SHA256SUMS.txt"
                            ),
                            "size": len(sums_text),
                        },
                    ],
                },
            )
        if request.url.host == "github.com" and request.url.path.endswith("SHA256SUMS.txt"):
            return httpx.Response(200, text=sums_text)
        if request.url.host == "github.com" and request.url.path.endswith("Setup.exe"):
            return httpx.Response(
                302,
                headers={"Location": "https://objects.githubusercontent.com/dl/Setup.exe"},
            )
        if request.url.host == "objects.githubusercontent.com":
            return httpx.Response(
                200,
                content=setup_bytes,
                headers={"Content-Length": str(len(setup_bytes))},
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(_mock_github)
    check = check_github_updates(
        current_version="0.1.0",
        project_root=tmp_path,
        transport=transport,
    )
    assert check.has_update is True
    assert check.update_channel == "release"
    assert check.latest_version == "v0.2.0"
    assert check.installer_asset is not None
    assert check.checksums_asset is not None

    progress_seen: list[tuple[int, int]] = []
    paths = AppPaths.create(project_root=tmp_path, data_dir=tmp_path / "data")
    applied = apply_update_result(
        check,
        paths=paths,
        transport=transport,
        on_progress=lambda dl, tot: progress_seen.append((dl, tot)),
        launch_external=False,
    )
    assert applied.mode == "installer_launched"
    assert applied.downloaded_file is not None and applied.downloaded_file.is_file()
    assert applied.downloaded_file.read_bytes() == setup_bytes
    assert progress_seen[-1] == (len(setup_bytes), len(setup_bytes))

    # 篡改文件字节 -> SHA-256 校验必须拦截并清理残留 .part 文件
    def _tampered_github(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("SHA256SUMS.txt"):
            return httpx.Response(200, text=sums_text)
        return httpx.Response(200, content=b"TAMPERED_BYTES")

    bad_dir = tmp_path / "bad_dl"
    with pytest.raises(UpdateSecurityError, match="SHA-256"):
        download_and_verify_release_asset(
            asset=check.installer_asset,
            checksums_asset=check.checksums_asset,
            dest_dir=bad_dir,
            transport=httpx.MockTransport(_tampered_github),
        )
    assert list(bad_dir.glob("*.part")) == []

    # 恶意跨站重定向 -> 必须拦截
    def _evil_redirect(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("SHA256SUMS.txt"):
            return httpx.Response(200, text=sums_text)
        return httpx.Response(302, headers={"Location": "https://evil.example.com/malware.exe"})

    with pytest.raises(UpdateSecurityError, match="白名单"):
        download_and_verify_release_asset(
            asset=check.installer_asset,
            checksums_asset=check.checksums_asset,
            dest_dir=bad_dir,
            transport=httpx.MockTransport(_evil_redirect),
        )

    # 缺少 SHA256SUMS.txt -> 必须拒绝
    with pytest.raises(UpdateSecurityError, match="SHA256SUMS"):
        download_and_verify_release_asset(
            asset=ReleaseAsset(
                name="Setup.exe",
                download_url="https://github.com/Heluowen/SilverPalace-Toolkit/a.exe",
                size_bytes=10,
            ),
            checksums_asset=None,
            dest_dir=bad_dir,
        )


def test_portable_zip_staging_and_zip_slip_blocking(tmp_path: Path) -> None:
    install_dir = tmp_path / "portable_install"
    (install_dir / "app").mkdir(parents=True)

    # 1. 合法便携包安全解压
    good_zip = tmp_path / "good_portable.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("SilverPalace-Toolkit-v0.2.0-win64-portable/app/SilverPalace.exe", b"NEW_APP")
        zf.writestr("SilverPalace-Toolkit-v0.2.0-win64-portable/SilverPalace-Toolkit.exe", b"NEW_L")

    staged = stage_portable_zip_update(
        good_zip,
        install_root=install_dir,
        temp_root=tmp_path / "temp_upd",
        launch_swapper=False,
    )
    assert staged.mode == "portable_staged"
    assert (
        tmp_path
        / "temp_upd"
        / "portable_update_stage"
        / "SilverPalace-Toolkit-v0.2.0-win64-portable"
        / "app"
        / "SilverPalace.exe"
    ).is_file()

    # 2. Zip-Slip 目录穿越压缩包必须拦截
    evil_zip = tmp_path / "evil_portable.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../../outside_escape.txt", b"pwn")

    with pytest.raises(UpdateSecurityError, match="穿越"):
        stage_portable_zip_update(
            evil_zip,
            install_root=install_dir,
            temp_root=tmp_path / "temp_upd_evil",
            launch_swapper=False,
        )


@pytest.mark.skipif(shutil.which("git") is None, reason="需要系统安装 git")
def test_git_main_fallback_detection_and_clean_fast_forward_sync(tmp_path: Path) -> None:
    """验证无 Release 时回退检查 main 最新提交，且脏工作区拒同步、干净工作区安全快进。"""
    git = shutil.which("git")
    assert git is not None

    remote_bare = tmp_path / "remote.git"
    work_a = tmp_path / "work_a"
    work_b = tmp_path / "work_b"

    def _run_git(args: list[str], cwd: Path | None = None) -> str:
        proc = subprocess.run(  # noqa: S603
            [git, *args],
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    _run_git(["init", "--bare", "-b", "main", str(remote_bare)])
    _run_git(["clone", str(remote_bare), str(work_a)])
    for key, val in (("user.name", "Test"), ("user.email", "test@example.com")):
        _run_git(["config", key, val], cwd=work_a)
    (work_a / "version.txt").write_text("v1\n", encoding="utf-8")
    _run_git(["add", "version.txt"], cwd=work_a)
    _run_git(["commit", "-m", "init"], cwd=work_a)
    _run_git(["push", "-u", "origin", "main"], cwd=work_a)

    _run_git(["clone", str(remote_bare), str(work_b)])
    for key, val in (("user.name", "Test"), ("user.email", "test@example.com")):
        _run_git(["config", key, val], cwd=work_b)

    # 远端推送新提交
    (work_a / "version.txt").write_text("v2\n", encoding="utf-8")
    _run_git(["add", "version.txt"], cwd=work_a)
    _run_git(["commit", "-m", "feat: new version"], cwd=work_a)
    _run_git(["push", "origin", "main"], cwd=work_a)
    remote_sha = _run_git(["rev-parse", "HEAD"], cwd=work_a)

    def _mock_no_release_new_commit(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/releases/latest"):
            return httpx.Response(404, json={"message": "Not Found"})
        if request.url.path.endswith("/commits/main"):
            return httpx.Response(
                200,
                json={
                    "sha": remote_sha,
                    "html_url": "https://github.com/Heluowen/SilverPalace-Toolkit/commit/"
                    + remote_sha,
                    "commit": {
                        "message": "feat: new version",
                        "committer": {"date": "2026-12-15T00:00:00Z"},
                    },
                },
            )
        return httpx.Response(404)

    check = check_github_updates(
        current_version="0.1.0",
        project_root=work_b,
        transport=httpx.MockTransport(_mock_no_release_new_commit),
    )
    assert check.has_update is True
    assert check.update_channel == "git_main"
    assert check.remote_commit == remote_sha

    # 工作区有未提交修改时拒绝覆盖
    (work_b / "local_dirty.txt").write_text("dirty", encoding="utf-8")
    with pytest.raises(UpdateError, match="未提交修改"):
        sync_git_workspace(work_b)
    (work_b / "local_dirty.txt").unlink()

    # 清理后安全快进同步至远端最新提交
    synced = sync_git_workspace(work_b)
    assert synced.mode == "git_synced"
    assert (work_b / "version.txt").read_text(encoding="utf-8") == "v2\n"


def test_rate_limit_fallback_detects_release_via_github_web_redirect(tmp_path: Path) -> None:
    """当 api.github.com 返回 403 限流时，自动切换至 github.com/releases/latest 302 探测新版。"""

    def _mock_403_with_web_redirect(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(403, json={"message": "API rate limit exceeded"})
        if request.url.host == "github.com" and request.url.path.endswith("/releases/latest"):
            return httpx.Response(
                302,
                headers={
                    "Location": (
                        "https://github.com/Heluowen/SilverPalace-Toolkit/releases/tag/v0.3.0"
                    )
                },
            )
        return httpx.Response(404)

    res = check_github_updates(
        current_version="0.1.0",
        project_root=tmp_path,
        transport=httpx.MockTransport(_mock_403_with_web_redirect),
    )
    assert res.has_update is True
    assert res.update_channel == "release"
    assert res.latest_version == "v0.3.0"
    assert res.installer_asset is not None
    assert res.installer_asset.name == "SilverPalace-Toolkit-v0.3.0-win64-Setup.exe"
    assert res.checksums_asset is not None
    assert res.checksums_asset.name == "SHA256SUMS.txt"
