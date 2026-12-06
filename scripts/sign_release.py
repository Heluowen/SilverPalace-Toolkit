"""发布签名维护者工具（R2）：生成离线 Ed25519 密钥对并对 SHA256SUMS.txt 签名/验签。"""

from __future__ import annotations

import argparse
import json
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SilverPalace Release Ed25519 离线签名工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_gen = sub.add_parser("keygen", help="生成新的离线 Ed25519 私钥种子（请妥善离线保管）")
    p_gen.add_argument("--out", required=True, help="私钥输出路径（严禁提交至 Git 仓库）")

    p_sign = sub.add_parser("sign", help="使用离线私钥对 SHA256SUMS.txt 生成 .sig 独立签名文件")
    p_sign.add_argument("target", help="目标清单文件（如 dist/SHA256SUMS.txt）")
    p_sign.add_argument("--key", required=True, help="离线 Ed25519 私钥文件路径")
    p_sign.add_argument("--out", default="", help="输出签名路径（默认 <target>.sig）")

    p_ver = sub.add_parser("verify", help="使用固定公钥校验 SHA256SUMS.txt.sig 签名")
    p_ver.add_argument("target", help="目标清单文件（如 dist/SHA256SUMS.txt）")
    p_ver.add_argument("--sig", required=True, help="独立签名文件路径（.sig）")
    p_ver.add_argument("--pubkey", required=True, help="64 位十六进制 Ed25519 公钥")

    args = parser.parse_args(argv)

    if args.cmd == "keygen":
        seed, pub = generate_ed25519_keypair()
        out_path = Path(args.out).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(seed.hex() + "\n", encoding="utf-8")
        print(f"已生成离线私钥（切勿提交仓库）：{out_path}")
        print(f"固定公钥（可写入 updater 信任策略）：{pub.hex()}")
        return 0

    if args.cmd == "sign":
        target = Path(args.target).resolve()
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
        raw_sig = Path(args.sig).read_text(encoding="utf-8").strip()
        sig_hex = (
            json.loads(raw_sig)["signature"]
            if raw_sig.startswith("{")
            else raw_sig.splitlines()[0].strip()
        )
        ok = ed25519_verify(
            bytes.fromhex(args.pubkey.strip()),
            target.read_bytes(),
            bytes.fromhex(sig_hex),
        )
        print("SIGNATURE_VALID" if ok else "SIGNATURE_INVALID")
        return 0 if ok else 2

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
