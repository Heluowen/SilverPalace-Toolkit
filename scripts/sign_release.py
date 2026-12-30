"""发布签名维护者工具（R2）：生成受权限保护的离线 Ed25519 私钥，并对 SHA256SUMS.txt 签名/验签。"""

from __future__ import annotations

import argparse
import ast
import contextlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_ed25519_module() -> Any:
    """零第三方依赖直接加载纯标准库 crypto_ed25519.py（供隔离签名 Job 无 pip 依赖运行）。"""
    mod_path = _REPO_ROOT / "src" / "silver_palace" / "crypto_ed25519.py"
    spec = importlib.util.spec_from_file_location("_sp_crypto_ed25519", mod_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _read_pinned_pubkey_hex() -> str:
    """静态 AST 解析 updater.py 中的 PINNED_RELEASE_ED25519_PUBKEY_HEX（零第三方导入）。"""
    updater_path = _REPO_ROOT / "src" / "silver_palace" / "updater.py"
    tree = ast.parse(updater_path.read_text(encoding="utf-8"), filename=str(updater_path))
    for node in tree.body:
        target_name = ""
        value_node: ast.expr | None = None
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_name = node.target.id
            value_node = node.value
        elif (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            target_name = node.targets[0].id
            value_node = node.value
        if (
            target_name == "PINNED_RELEASE_ED25519_PUBKEY_HEX"
            and isinstance(value_node, ast.Constant)
            and isinstance(value_node.value, str)
        ):
            val = value_node.value.strip()
            if re.fullmatch(r"[0-9a-fA-F]{64}", val):
                return val
    return ""


_crypto = _load_ed25519_module()
ed25519_public_key_from_seed = _crypto.ed25519_public_key_from_seed
ed25519_sign = _crypto.ed25519_sign
ed25519_verify = _crypto.ed25519_verify
generate_ed25519_keypair = _crypto.generate_ed25519_keypair


def _restrict_private_key_permissions_ctypes(key_path: Path) -> None:
    """零第三方依赖（如 python -S）纯标准库 Win32 句柄级受保护 DACL（零子进程、防 TOCTOU）。"""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32

    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL

    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    advapi32.SetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetSecurityInfo.restype = wintypes.DWORD

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        raise RuntimeError("无法读取当前进程令牌以收紧私钥文件权限。")
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            raise RuntimeError("无法获取当前用户 SID 长度。")
        tok_buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token, 1, tok_buf, needed.value, ctypes.byref(needed)):
            raise RuntimeError("无法读取当前用户 TokenUser SID。")
        user_psid = ctypes.c_void_p.from_buffer(tok_buf).value
        sid_ptr = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(user_psid, ctypes.byref(sid_ptr)):
            raise RuntimeError("无法格式化当前用户 SID。")
        try:
            user_sid_str = str(sid_ptr.value or "").strip()
        finally:
            kernel32.LocalFree(sid_ptr)
    finally:
        kernel32.CloseHandle(token)

    if not user_sid_str.startswith("S-1-"):
        raise RuntimeError("解析当前 Windows 用户 SID 失败，拒绝写入未受保护的私钥文件。")

    sddl = f"D:P(A;;FA;;;{user_sid_str})(A;;FA;;;SY)"
    p_sd = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(p_sd), None
    ):
        raise RuntimeError("构造受保护私钥文件安全描述符（SDDL）失败。")
    try:
        dacl_present = wintypes.BOOL(0)
        p_dacl = ctypes.c_void_p()
        dacl_defaulted = wintypes.BOOL(0)
        if (
            not advapi32.GetSecurityDescriptorDacl(
                p_sd,
                ctypes.byref(dacl_present),
                ctypes.byref(p_dacl),
                ctypes.byref(dacl_defaulted),
            )
            or not dacl_present.value
        ):
            raise RuntimeError("提取私钥文件受保护 DACL 失败。")

        invalid_handle = ctypes.c_void_p(-1).value
        f_handle = kernel32.CreateFileW(
            str(key_path),
            0x00040000 | 0x00020000,  # WRITE_DAC | READ_CONTROL
            0x00000001 | 0x00000002 | 0x00000004,
            None,
            3,  # OPEN_EXISTING
            0x00200000,  # FILE_FLAG_OPEN_REPARSE_POINT
            None,
        )
        if not f_handle or f_handle == invalid_handle:
            raise OSError(f"无法打开私钥文件句柄以施加 DACL：{key_path}")
        try:
            info_buf = ctypes.create_string_buffer(64)
            if kernel32.GetFileInformationByHandle(f_handle, info_buf):
                attrs = int(wintypes.DWORD.from_buffer(info_buf).value)
                if attrs & 0x0400:
                    raise OSError(f"安全拦截：私钥目标路径为重解析点或符号链接：{key_path}")
            # SE_FILE_OBJECT=1, DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
            rc = int(
                advapi32.SetSecurityInfo(
                    f_handle,
                    1,
                    0x00000004 | 0x80000000,
                    None,
                    None,
                    p_dacl,
                    None,
                )
            )
            if rc not in (0, 1, 50):
                raise OSError(f"SetSecurityInfo 收紧私钥权限失败（winerror={rc}）。")
        finally:
            kernel32.CloseHandle(f_handle)
    finally:
        kernel32.LocalFree(p_sd)


def _restrict_private_key_permissions(key_path: Path) -> None:
    """收紧私钥文件本机权限：Windows 优先 pywin32，缺第三方依赖时降级纯 ctypes 句柄级 DACL。"""
    if sys.platform != "win32":
        key_path.chmod(0o600)
        return
    try:
        import ntsecuritycon as con
        import win32api
        import win32con
        import win32file
        import win32security
    except ImportError:
        _restrict_private_key_permissions_ctypes(key_path)
        return

    file_flag_open_reparse_point = 0x00200000

    process_handle = win32api.GetCurrentProcess()
    token_handle = win32security.OpenProcessToken(process_handle, win32con.TOKEN_QUERY)
    try:
        user_sid, _ = win32security.GetTokenInformation(token_handle, win32security.TokenUser)
    finally:
        win32api.CloseHandle(token_handle)

    system_sid = win32security.CreateWellKnownSid(win32security.WinLocalSystemSid, None)
    dacl = win32security.ACL()
    dacl.AddAccessAllowedAce(win32security.ACL_REVISION, con.FILE_ALL_ACCESS, user_sid)
    dacl.AddAccessAllowedAce(win32security.ACL_REVISION, con.FILE_ALL_ACCESS, system_sid)
    sec_info = (
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION
    )
    handle = win32file.CreateFile(
        str(key_path),
        win32con.WRITE_DAC | win32con.READ_CONTROL,
        0,
        None,
        win32con.OPEN_EXISTING,
        file_flag_open_reparse_point,
        None,
    )
    try:
        win32security.SetSecurityInfo(
            handle,
            win32security.SE_FILE_OBJECT,
            sec_info,
            None,
            None,
            dacl,
            None,
        )
    finally:
        win32file.CloseHandle(handle)


def _write_protected_private_key(out_path: Path, content: str, *, force: bool = False) -> None:
    """先创建并锁定文件权限，再写入明文私钥（消除先写后改权竞态，默认禁止误覆写已有私钥）。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists():
        if not force:
            raise FileExistsError(
                f"目标私钥文件已存在（防误覆写，如需覆盖请传 --force）：{out_path}"
            )
        out_path.unlink()

    if sys.platform != "win32":
        fd = os.open(str(out_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(content)
        return

    # Windows：先以独占方式创建空文件并锁定 DACL，再写入私钥内容，确保明文永不以宽松权限落盘
    fd = os.open(str(out_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    try:
        _restrict_private_key_permissions(out_path)
        out_path.write_text(content, encoding="utf-8")
    except Exception:
        out_path.unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(OSError, ValueError):
                reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="SilverPalace Release Ed25519 离线签名工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_gen = sub.add_parser("keygen", help="生成新的离线 Ed25519 私钥种子（自动收紧本机文件权限）")
    p_gen.add_argument("--out", required=True, help="私钥输出路径（严禁提交至 Git 仓库）")
    p_gen.add_argument("--force", action="store_true", help="显式允许覆盖已存在的私钥文件")

    p_sign = sub.add_parser("sign", help="使用离线私钥或 CI Secret 环境变量签发 .sig 独立签名")
    p_sign.add_argument("target", help="目标清单文件（如 dist/SHA256SUMS.txt）")
    key_group = p_sign.add_mutually_exclusive_group(required=True)
    key_group.add_argument("--key", help="离线 Ed25519 私钥文件路径")
    key_group.add_argument(
        "--key-env", help="包含 64 位十六进制私钥种子的环境变量名（CI Secret 用）"
    )
    p_sign.add_argument("--out", default="", help="输出签名路径（默认 <target>.sig）")

    p_ver = sub.add_parser("verify", help="使用固定公钥校验 SHA256SUMS.txt.sig 签名")
    p_ver.add_argument("target", help="目标清单文件（如 dist/SHA256SUMS.txt）")
    p_ver.add_argument("--sig", required=True, help="独立签名文件路径（.sig）")
    pub_group = p_ver.add_mutually_exclusive_group(required=True)
    pub_group.add_argument("--pubkey", help="64 位十六进制 Ed25519 公钥")
    pub_group.add_argument(
        "--pubkey-from-updater",
        action="store_true",
        help="直接读取 updater.PINNED_RELEASE_ED25519_PUBKEY_HEX 校验签名一致性",
    )

    args = parser.parse_args(argv)

    if args.cmd == "keygen":
        seed, pub = generate_ed25519_keypair()
        raw_out = Path(args.out)
        if raw_out.is_symlink():
            print(f"[error] 拒绝向符号链接路径写入私钥：{raw_out}", file=sys.stderr)
            return 2
        out_path = raw_out.resolve()
        try:
            _write_protected_private_key(out_path, seed.hex() + "\n", force=bool(args.force))
        except (FileExistsError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"[error] {exc}", file=sys.stderr)
            return 2
        print(f"已生成受保护离线私钥（切勿提交仓库）：{out_path}")
        print(f"固定公钥（可写入 updater 信任锚）：{pub.hex()}")
        return 0

    if args.cmd == "sign":
        target = Path(args.target).resolve()
        if args.key_env:
            key_hex = (os.environ.get(args.key_env) or "").strip()
            if not key_hex:
                print(f"[error] 环境变量 {args.key_env} 未设置或为空。", file=sys.stderr)
                return 2
        else:
            key_hex = Path(args.key).read_text(encoding="utf-8").strip()

        seed = bytes.fromhex(key_hex)
        pub = ed25519_public_key_from_seed(seed)
        sig = ed25519_sign(seed, target.read_bytes())
        sig_path = Path(args.out).resolve() if args.out else Path(f"{target}.sig")
        sig_doc = {
            "alg": "ed25519",
            "public_key": pub.hex(),
            "signature": sig.hex(),
        }
        sig_path.write_text(json.dumps(sig_doc, indent=2) + "\n", encoding="utf-8")
        print(f"已生成独立签名：{sig_path}")
        return 0

    if args.cmd == "verify":
        target = Path(args.target).resolve()
        pub_hex = (
            _read_pinned_pubkey_hex() if args.pubkey_from_updater else str(args.pubkey).strip()
        )
        if not pub_hex:
            print("[error] updater.PINNED_RELEASE_ED25519_PUBKEY_HEX 尚未配置。", file=sys.stderr)
            return 2
        raw_sig = Path(args.sig).read_text(encoding="utf-8").strip()
        sig_hex = (
            json.loads(raw_sig)["signature"]
            if raw_sig.startswith("{")
            else raw_sig.splitlines()[0].strip()
        )
        ok = ed25519_verify(
            bytes.fromhex(pub_hex),
            target.read_bytes(),
            bytes.fromhex(sig_hex),
        )
        print("SIGNATURE_VALID" if ok else "SIGNATURE_INVALID")
        return 0 if ok else 2

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
