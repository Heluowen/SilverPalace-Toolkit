"""发布签名维护者工具（R2）：生成受权限保护的离线 Ed25519 私钥，并对 SHA256SUMS.txt 签名/验签。"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from pathlib import Path

if __package__ in (None, ""):
    _repo_root = str(Path(__file__).resolve().parents[1])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from silver_palace.crypto_ed25519 import (
    ed25519_public_key_from_seed,
    ed25519_sign,
    ed25519_verify,
    generate_ed25519_keypair,
)
from silver_palace.updater import PINNED_RELEASE_ED25519_PUBKEY_HEX


def _restrict_private_key_permissions(key_path: Path) -> None:
    """收紧私钥文件本机权限：Windows 仅当前用户+SYSTEM 可读写，POSIX 设为 0o600。"""
    if sys.platform != "win32":
        key_path.chmod(0o600)
        return
    try:
        import ntsecuritycon as con
        import win32api
        import win32security

        user_sid, _, _ = win32security.LookupAccountName(None, win32api.GetUserName())
        system_sid = win32security.CreateWellKnownSid(win32security.WinLocalSystemSid)
        dacl = win32security.ACL()
        dacl.AddAccessAllowedAce(win32security.ACL_REVISION, con.FILE_ALL_ACCESS, user_sid)
        dacl.AddAccessAllowedAce(win32security.ACL_REVISION, con.FILE_ALL_ACCESS, system_sid)
        win32security.SetNamedSecurityInfo(
            str(key_path),
            win32security.SE_FILE_OBJECT,
            win32security.DACL_SECURITY_INFORMATION
            | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
            None,
            None,
            dacl,
            None,
        )
    except Exception as exc:
        print(
            f"[warn] Windows 私钥权限收紧跳过（请手动确保目录仅本人可读）：{exc}", file=sys.stderr
        )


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
        out_path = Path(args.out).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(seed.hex() + "\n", encoding="utf-8")
        _restrict_private_key_permissions(out_path)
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
            (PINNED_RELEASE_ED25519_PUBKEY_HEX or "").strip()
            if args.pubkey_from_updater
            else str(args.pubkey).strip()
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
