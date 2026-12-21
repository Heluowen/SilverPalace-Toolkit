"""内置 GitHub 更新程序测试：版本比较、域名白名单、SHA-256 强制校验、便携包防穿越与 Git 同步。"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import httpx
import pytest

from silver_palace.crypto_ed25519 import (
    ed25519_public_key_from_seed,
    ed25519_sign,
    ed25519_verify,
    generate_ed25519_keypair,
)
from silver_palace.paths import AppPaths
from silver_palace.updater import (
    DEFAULT_TRUST_POLICY,
    PINNED_RELEASE_ED25519_PUBKEY_HEX,
    ReleaseAsset,
    UpdateError,
    UpdateSecurityError,
    UpdateTrustPolicy,
    apply_update_result,
    check_github_updates,
    download_and_verify_release_asset,
    is_newer_version,
    is_portable_install,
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
    sha_only_policy = UpdateTrustPolicy(
        pinned_ed25519_public_key_hex=None,
        require_detached_signature=False,
    )
    applied = apply_update_result(
        check,
        paths=paths,
        trust_policy=sha_only_policy,
        transport=transport,
        on_progress=lambda dl, tot: progress_seen.append((dl, tot)),
        launch_external=False,
    )
    assert applied.mode == "installer_launched"
    assert applied.downloaded_file is not None and applied.downloaded_file.is_file()
    assert applied.downloaded_file.read_bytes() == setup_bytes
    assert progress_seen[-1] == (len(setup_bytes), len(setup_bytes))

    # 默认信任策略已强制启用 Ed25519 独立签名（fail-closed），未附带 .sig 时直接拦截
    assert DEFAULT_TRUST_POLICY.require_detached_signature is True
    pinned_hex = PINNED_RELEASE_ED25519_PUBKEY_HEX
    assert pinned_hex is not None
    assert len(bytes.fromhex(pinned_hex)) == 32
    with pytest.raises(UpdateSecurityError, match=r"SHA256SUMS\.txt\.sig"):
        apply_update_result(
            check,
            paths=paths,
            transport=transport,
            launch_external=False,
        )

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
            trust_policy=sha_only_policy,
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
            trust_policy=sha_only_policy,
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


def test_ed25519_rfc8032_vectors_and_detached_signature_trust_anchor(tmp_path: Path) -> None:
    """R2：验证纯标准库 RFC 8032 Ed25519 官方测试向量与更新清单独立签名/Authenticode 强校验。"""
    # RFC 8032 Section 7.1 TEST 1 (empty message)
    seed_1 = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    pub_1_expected = bytes.fromhex(
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
    )
    sig_1_expected = bytes.fromhex(
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    )
    assert ed25519_public_key_from_seed(seed_1) == pub_1_expected
    assert ed25519_sign(seed_1, b"") == sig_1_expected
    assert ed25519_verify(pub_1_expected, b"", sig_1_expected) is True
    assert ed25519_verify(pub_1_expected, b"tampered", sig_1_expected) is False

    # 独立离线签名校验端到端：正确签名放行，伪造签名/缺少签名/未签名 EXE(开启 Authenticode) 全部拦截
    maintainer_seed, maintainer_pub = generate_ed25519_keypair()
    attacker_seed, _ = generate_ed25519_keypair()

    pkg_bytes = b"VERIFIED_RELEASE_BINARY_V020"
    pkg_sha = hashlib.sha256(pkg_bytes).hexdigest()
    sums_bytes = f"{pkg_sha}  SilverPalace-Toolkit-v0.2.0-win64-Setup.exe\n".encode()
    valid_sig_json = json.dumps(
        {"alg": "ed25519", "signature": ed25519_sign(maintainer_seed, sums_bytes).hex()}
    )
    forged_sig_json = json.dumps(
        {"alg": "ed25519", "signature": ed25519_sign(attacker_seed, sums_bytes).hex()}
    )

    asset = ReleaseAsset(
        name="SilverPalace-Toolkit-v0.2.0-win64-Setup.exe",
        download_url="https://github.com/Heluowen/SilverPalace-Toolkit/releases/download/v0.2.0/Setup.exe",
        size_bytes=len(pkg_bytes),
    )
    sums_asset = ReleaseAsset(
        name="SHA256SUMS.txt",
        download_url="https://github.com/Heluowen/SilverPalace-Toolkit/releases/download/v0.2.0/SHA256SUMS.txt",
        size_bytes=len(sums_bytes),
    )
    sig_asset = ReleaseAsset(
        name="SHA256SUMS.txt.sig",
        download_url="https://github.com/Heluowen/SilverPalace-Toolkit/releases/download/v0.2.0/SHA256SUMS.txt.sig",
        size_bytes=len(valid_sig_json),
    )
    strict_policy = UpdateTrustPolicy(pinned_ed25519_public_key_hex=maintainer_pub.hex())

    def _make_transport(sig_body: str) -> httpx.MockTransport:
        def _handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("SHA256SUMS.txt"):
                return httpx.Response(200, content=sums_bytes)
            if request.url.path.endswith("SHA256SUMS.txt.sig"):
                return httpx.Response(200, text=sig_body)
            return httpx.Response(200, content=pkg_bytes)

        return httpx.MockTransport(_handler)

    # 1. 合法独立签名通过
    ok_path = download_and_verify_release_asset(
        asset=asset,
        checksums_asset=sums_asset,
        signature_asset=sig_asset,
        trust_policy=strict_policy,
        dest_dir=tmp_path / "sig_ok",
        transport=_make_transport(valid_sig_json),
    )
    assert ok_path.is_file()

    # 2. 攻击者伪造签名（即使 SHA256SUMS 一致）必须被 Ed25519 公钥拦截
    with pytest.raises(UpdateSecurityError, match="Ed25519"):
        download_and_verify_release_asset(
            asset=asset,
            checksums_asset=sums_asset,
            signature_asset=sig_asset,
            trust_policy=strict_policy,
            dest_dir=tmp_path / "sig_forged",
            transport=_make_transport(forged_sig_json),
        )

    # 3. 缺失 .sig 附件必须被拦截
    with pytest.raises(UpdateSecurityError, match=r"SHA256SUMS\.txt\.sig"):
        download_and_verify_release_asset(
            asset=asset,
            checksums_asset=sums_asset,
            signature_asset=None,
            trust_policy=strict_policy,
            dest_dir=tmp_path / "sig_missing",
            transport=_make_transport(valid_sig_json),
        )

    # 4. Windows 下开启 Authenticode 强校验时，未签名二进制必须被 WinVerifyTrust 拒绝
    if sys.platform == "win32":
        auth_policy = UpdateTrustPolicy(
            pinned_ed25519_public_key_hex=maintainer_pub.hex(),
            require_authenticode=True,
        )
        with pytest.raises(UpdateSecurityError, match="Authenticode"):
            download_and_verify_release_asset(
                asset=asset,
                checksums_asset=sums_asset,
                signature_asset=sig_asset,
                trust_policy=auth_policy,
                dest_dir=tmp_path / "auth_fail",
                transport=_make_transport(valid_sig_json),
            )


def test_portable_zip_bomb_limits_entries_size_total_and_ratio(tmp_path: Path) -> None:
    """R3：便携更新包解压严格执行条目数、单文件体积、总解压体积与压缩比四重防炸弹上限。"""
    install_dir = tmp_path / "inst"
    (install_dir / "app").mkdir(parents=True)

    # 1. 条目数超限
    many_zip = tmp_path / "many.zip"
    with zipfile.ZipFile(many_zip, "w") as zf:
        for i in range(6):
            zf.writestr(f"app/f{i}.txt", b"ok")
    with pytest.raises(UpdateSecurityError, match="条目数"):
        stage_portable_zip_update(
            many_zip,
            install_root=install_dir,
            temp_root=tmp_path / "t_many",
            launch_swapper=False,
            max_entries=3,
        )

    # 2. 单文件超限
    big_single_zip = tmp_path / "big_single.zip"
    with zipfile.ZipFile(big_single_zip, "w") as zf:
        zf.writestr("app/big.bin", b"x" * 10_000)
    with pytest.raises(UpdateSecurityError, match="单文件"):
        stage_portable_zip_update(
            big_single_zip,
            install_root=install_dir,
            temp_root=tmp_path / "t_single",
            launch_swapper=False,
            max_single_file_bytes=4096,
        )

    # 3. 总解压体积超限
    big_total_zip = tmp_path / "big_total.zip"
    with zipfile.ZipFile(big_total_zip, "w") as zf:
        zf.writestr("app/a.bin", b"a" * 3000)
        zf.writestr("app/b.bin", b"b" * 3000)
    with pytest.raises(UpdateSecurityError, match="总解压体积"):
        stage_portable_zip_update(
            big_total_zip,
            install_root=install_dir,
            temp_root=tmp_path / "t_total",
            launch_swapper=False,
            max_total_bytes=5000,
        )

    # 4. 极高压缩比 ZIP 炸弹（1.5MB 全零数据压缩后仅 ~1.5KB，压缩比 > 900:1）
    ratio_zip = tmp_path / "bomb_ratio.zip"
    with zipfile.ZipFile(ratio_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("app/zeros.bin", b"\x00" * (1536 * 1024))
    with pytest.raises(UpdateSecurityError, match="压缩比"):
        stage_portable_zip_update(
            ratio_zip,
            install_root=install_dir,
            temp_root=tmp_path / "t_ratio",
            launch_swapper=False,
            max_compression_ratio=50.0,
        )
    assert not (tmp_path / "t_ratio" / "portable_update_stage").exists()


def test_portable_install_detection_and_in_place_update_preference(tmp_path: Path) -> None:
    """便携版无 unins*.exe 时应优先走 portable.zip 原地替换，避免被 Setup.exe 装到新目录。"""
    portable_dir = tmp_path / "portable_root"
    (portable_dir / "app").mkdir(parents=True)
    assert is_portable_install(portable_dir) is True

    installed_dir = tmp_path / "installed_root"
    (installed_dir / "app").mkdir(parents=True)
    (installed_dir / "unins000.exe").write_bytes(b"UNINS")
    assert is_portable_install(installed_dir) is False
    assert is_portable_install(tmp_path / "no_app") is False

    # 构造同时含 Setup.exe 与 portable.zip 的 Release
    zip_path = tmp_path / "src_portable.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("SilverPalace-Toolkit-v1.0.6-win64-portable/app/SilverPalace.exe", b"NEW_APP")
        zf.writestr("SilverPalace-Toolkit-v1.0.6-win64-portable/SilverPalace-Toolkit.exe", b"NEW_L")
    zip_bytes = zip_path.read_bytes()
    setup_bytes = b"FAKE_SETUP_BINARY"
    sums_text = (
        f"{hashlib.sha256(setup_bytes).hexdigest()}  SilverPalace-Toolkit-v1.0.6-win64-Setup.exe\n"
        f"{hashlib.sha256(zip_bytes).hexdigest()}  SilverPalace-Toolkit-v1.0.6-win64-portable.zip\n"
    )
    seed, pub = generate_ed25519_keypair()
    sig_hex = ed25519_sign(seed, sums_text.encode("utf-8")).hex()

    def _mock_dual(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/releases/latest"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v1.0.6",
                    "html_url": "https://github.com/Heluowen/SilverPalace-Toolkit/releases/tag/v1.0.6",
                    "body": "fix portable updater",
                    "assets": [
                        {
                            "name": "SilverPalace-Toolkit-v1.0.6-win64-Setup.exe",
                            "browser_download_url": (
                                "https://github.com/Heluowen/SilverPalace-Toolkit/releases/"
                                "download/v1.0.6/SilverPalace-Toolkit-v1.0.6-win64-Setup.exe"
                            ),
                            "size": len(setup_bytes),
                        },
                        {
                            "name": "SilverPalace-Toolkit-v1.0.6-win64-portable.zip",
                            "browser_download_url": (
                                "https://github.com/Heluowen/SilverPalace-Toolkit/releases/"
                                "download/v1.0.6/SilverPalace-Toolkit-v1.0.6-win64-portable.zip"
                            ),
                            "size": len(zip_bytes),
                        },
                        {
                            "name": "SHA256SUMS.txt",
                            "browser_download_url": (
                                "https://github.com/Heluowen/SilverPalace-Toolkit/releases/"
                                "download/v1.0.6/SHA256SUMS.txt"
                            ),
                            "size": len(sums_text),
                        },
                        {
                            "name": "SHA256SUMS.txt.sig",
                            "browser_download_url": (
                                "https://github.com/Heluowen/SilverPalace-Toolkit/releases/"
                                "download/v1.0.6/SHA256SUMS.txt.sig"
                            ),
                            "size": len(sig_hex),
                        },
                    ],
                },
            )
        if request.url.path.endswith("SHA256SUMS.txt"):
            return httpx.Response(200, text=sums_text)
        if request.url.path.endswith("SHA256SUMS.txt.sig"):
            return httpx.Response(200, text=sig_hex)
        if request.url.path.endswith("portable.zip"):
            return httpx.Response(200, content=zip_bytes)
        if request.url.path.endswith("Setup.exe"):
            return httpx.Response(200, content=setup_bytes)
        return httpx.Response(404)

    transport = httpx.MockTransport(_mock_dual)
    check = check_github_updates(
        current_version="1.0.1",
        project_root=portable_dir,
        transport=transport,
    )
    policy = UpdateTrustPolicy(
        pinned_ed25519_public_key_hex=pub.hex(),
        require_detached_signature=True,
    )
    paths = AppPaths.create(project_root=portable_dir, data_dir=tmp_path / "data_port")
    res_portable = apply_update_result(
        check,
        paths=paths,
        trust_policy=policy,
        transport=transport,
        launch_external=False,
        prefer_portable=True,
    )
    assert res_portable.mode == "portable_staged"
    assert res_portable.downloaded_file is not None
    assert res_portable.downloaded_file.name.endswith("portable.zip")

    res_installer = apply_update_result(
        check,
        paths=paths,
        trust_policy=policy,
        transport=transport,
        launch_external=False,
        prefer_portable=False,
    )
    assert res_installer.mode == "installer_launched"
    assert res_installer.downloaded_file is not None
    assert res_installer.downloaded_file.name.endswith("Setup.exe")
