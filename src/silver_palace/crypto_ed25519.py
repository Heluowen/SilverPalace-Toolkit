"""零外部依赖 RFC 8032 Ed25519 独立签名校验与 Windows 原生 WinVerifyTrust Authenticode 校验。"""

from __future__ import annotations

import ctypes
import hashlib
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final

# =============================================================================
# 1. RFC 8032 Ed25519 纯标准库实现（用于 SHA256SUMS.txt.sig 独立离线签名信任锚）
# =============================================================================
_P: Final[int] = (1 << 255) - 19
_L: Final[int] = (1 << 252) + 27742317777372353535851937790883648493
_D: Final[int] = (-121665 * pow(121666, _P - 2, _P)) % _P
_SQRT_M1: Final[int] = pow(2, (_P - 1) // 4, _P)

_Point = tuple[int, int, int, int]  # 扩展扭曲爱德华兹坐标 (X, Y, Z, T)


def _ed_recover_x(y: int, sign: int) -> int | None:
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow((_D * y * y + 1) % _P, _P - 2, _P) % _P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = (x * _SQRT_M1) % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


def _ed_point_add(p1: _Point, p2: _Point) -> _Point:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (2 * _D * t1 * t2) % _P
    d = (2 * z1 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _ed_point_double(p: _Point) -> _Point:
    x1, y1, z1, _ = p
    a = (x1 * x1) % _P
    b = (y1 * y1) % _P
    c = (2 * z1 * z1) % _P
    h = (a + b) % _P
    e = (h - pow(x1 + y1, 2, _P)) % _P
    g = (a - b) % _P
    f = (c + g) % _P
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _ed_scalar_mult(s: int, p: _Point) -> _Point:
    result: _Point = (0, 1, 1, 0)
    addend = p
    while s > 0:
        if s & 1:
            result = _ed_point_add(result, addend)
        addend = _ed_point_double(addend)
        s >>= 1
    return result


def _ed_point_equal(p1: _Point, p2: _Point) -> bool:
    x1, y1, z1, _ = p1
    x2, y2, z2, _ = p2
    return ((x1 * z2 - x2 * z1) % _P == 0) and ((y1 * z2 - y2 * z1) % _P == 0)


def _ed_point_compress(p: _Point) -> bytes:
    x, y, z, _ = p
    zinv = pow(z, _P - 2, _P)
    ax = (x * zinv) % _P
    ay = (y * zinv) % _P
    enc = bytearray(ay.to_bytes(32, "little"))
    if ax & 1:
        enc[31] |= 0x80
    return bytes(enc)


def _ed_point_decompress(encoded: bytes) -> _Point | None:
    if len(encoded) != 32:
        return None
    y_int = int.from_bytes(encoded, "little")
    sign = (y_int >> 255) & 1
    y = y_int & ((1 << 255) - 1)
    x = _ed_recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, (x * y) % _P)


_BY: Final[int] = (4 * pow(5, _P - 2, _P)) % _P
_BX: Final[int] = _ed_recover_x(_BY, 0) or 0
_BASE_POINT: Final[_Point] = (_BX, _BY, 1, (_BX * _BY) % _P)


def _clamp_scalar(digest_prefix: bytes) -> int:
    buf = bytearray(digest_prefix[:32])
    buf[0] &= 248
    buf[31] &= 127
    buf[31] |= 64
    return int.from_bytes(buf, "little")


def ed25519_public_key_from_seed(seed: bytes) -> bytes:
    """从 32 字节 Ed25519 私钥种子派生 32 字节公钥。"""
    if len(seed) != 32:
        raise ValueError("Ed25519 私钥种子必须严格为 32 字节。")
    h = hashlib.sha512(seed).digest()
    a = _clamp_scalar(h[:32])
    return _ed_point_compress(_ed_scalar_mult(a, _BASE_POINT))


def generate_ed25519_keypair() -> tuple[bytes, bytes]:
    """使用加密安全随机源生成 Ed25519 密钥对 `(seed_32, public_key_32)`。"""
    seed = secrets.token_bytes(32)
    return seed, ed25519_public_key_from_seed(seed)


def ed25519_sign(seed: bytes, message: bytes) -> bytes:
    """使用 32 字节 Ed25519 种子对消息生成 64 字节确定性签名（RFC 8032）。"""
    if len(seed) != 32:
        raise ValueError("Ed25519 私钥种子必须严格为 32 字节。")
    h = hashlib.sha512(seed).digest()
    a = _clamp_scalar(h[:32])
    prefix = h[32:]
    pub = _ed_point_compress(_ed_scalar_mult(a, _BASE_POINT))

    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    r_enc = _ed_point_compress(_ed_scalar_mult(r, _BASE_POINT))
    k = int.from_bytes(hashlib.sha512(r_enc + pub + message).digest(), "little") % _L
    s = (r + k * a) % _L
    return r_enc + s.to_bytes(32, "little")


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """严格校验 RFC 8032 Ed25519 签名（任何格式非法或签名不匹配均安全返回 False）。"""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    a_point = _ed_point_decompress(public_key)
    r_point = _ed_point_decompress(signature[:32])
    if a_point is None or r_point is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _L:
        return False

    k = (
        int.from_bytes(hashlib.sha512(signature[:32] + public_key + message).digest(), "little")
        % _L
    )
    lhs = _ed_scalar_mult(8 * s, _BASE_POINT)
    rhs = _ed_point_add(_ed_scalar_mult(8, r_point), _ed_scalar_mult(8 * k, a_point))
    return _ed_point_equal(lhs, rhs)


# =============================================================================
# 2. Windows 原生 Authenticode 代码签名校验（wintrust.WinVerifyTrust）
# =============================================================================
@dataclass(frozen=True, slots=True)
class AuthenticodeResult:
    """Windows Authenticode 代码签名验证结果（支持签名主体 Subject 与证书指纹钉扎）。"""

    trusted: bool
    status_code: int
    message: str
    signer_subject: str | None = None
    signer_thumbprint_sha256: str | None = None


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _WinTrustFileInfo(ctypes.Structure):
    _fields_ = [
        ("cbStruct", ctypes.c_uint32),
        ("pcwszFilePath", ctypes.c_wchar_p),
        ("hFile", ctypes.c_void_p),
        ("pgKnownSubject", ctypes.c_void_p),
    ]


class _WinTrustDataUnion(ctypes.Union):
    _fields_ = [("pFile", ctypes.POINTER(_WinTrustFileInfo))]


class _WinTrustData(ctypes.Structure):
    _fields_ = [
        ("cbStruct", ctypes.c_uint32),
        ("pPolicyCallbackData", ctypes.c_void_p),
        ("pSIPClientData", ctypes.c_void_p),
        ("dwUIChoice", ctypes.c_uint32),
        ("fdwRevocationChecks", ctypes.c_uint32),
        ("dwUnionChoice", ctypes.c_uint32),
        ("union", _WinTrustDataUnion),
        ("dwStateAction", ctypes.c_uint32),
        ("hWVTStateData", ctypes.c_void_p),
        ("pwszURLReference", ctypes.c_wchar_p),
        ("dwProvFlags", ctypes.c_uint32),
        ("dwUIContext", ctypes.c_uint32),
        ("pSignatureSettings", ctypes.c_void_p),
    ]


def _extract_authenticode_signer_info(file_path: Path) -> tuple[str | None, str | None]:
    """通过 Win32 crypt32.CryptQueryObject 提取 PE 代码签名者证书的 Subject 与 SHA-256 指纹。"""
    if sys.platform != "win32":
        return None, None
    crypt32 = ctypes.windll.crypt32

    class _CertContext(ctypes.Structure):
        _fields_ = [
            ("dwCertEncodingType", ctypes.c_uint32),
            ("pbCertEncoded", ctypes.POINTER(ctypes.c_ubyte)),
            ("cbCertEncoded", ctypes.c_uint32),
            ("pCertInfo", ctypes.c_void_p),
            ("hCertStore", ctypes.c_void_p),
        ]

    cert_query_object_file = 1
    cert_query_content_flag_pkcs7_signed_embed = 1 << 10
    cert_query_format_flag_binary = 1 << 1
    cert_name_simple_display_type = 4

    h_store = ctypes.c_void_p()
    h_msg = ctypes.c_void_p()
    crypt32.CryptQueryObject.argtypes = [
        ctypes.c_uint32,
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    crypt32.CryptQueryObject.restype = ctypes.c_int

    ok = crypt32.CryptQueryObject(
        cert_query_object_file,
        str(file_path.resolve()),
        cert_query_content_flag_pkcs7_signed_embed,
        cert_query_format_flag_binary,
        0,
        None,
        None,
        None,
        ctypes.byref(h_store),
        ctypes.byref(h_msg),
        None,
    )
    if not ok or not h_store.value:
        return None, None

    crypt32.CertEnumCertificatesInStore.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    crypt32.CertEnumCertificatesInStore.restype = ctypes.POINTER(_CertContext)
    crypt32.CertGetNameStringW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.c_uint32,
    ]
    crypt32.CertGetNameStringW.restype = ctypes.c_uint32
    crypt32.CertFreeCertificateContext.argtypes = [ctypes.c_void_p]
    crypt32.CertCloseStore.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    crypt32.CryptMsgClose.argtypes = [ctypes.c_void_p]

    subject: str | None = None
    thumb_sha256: str | None = None
    try:
        ctx_ptr = crypt32.CertEnumCertificatesInStore(h_store, None)
        if ctx_ptr:
            try:
                ctx = ctx_ptr.contents
                der = bytes(ctypes.string_at(ctx.pbCertEncoded, ctx.cbCertEncoded))
                thumb_sha256 = hashlib.sha256(der).hexdigest()
                buf = ctypes.create_unicode_buffer(512)
                n = crypt32.CertGetNameStringW(
                    ctx_ptr, cert_name_simple_display_type, 0, None, buf, 512
                )
                if n > 1:
                    subject = buf.value.strip()
            finally:
                crypt32.CertFreeCertificateContext(ctx_ptr)
    finally:
        crypt32.CertCloseStore(h_store, 0)
        if h_msg.value:
            crypt32.CryptMsgClose(h_msg)
    return subject, thumb_sha256


def verify_authenticode_win32(
    file_path: Path,
    *,
    expected_subject_substring: str | None = None,
    expected_thumbprint_sha256: str | None = None,
) -> AuthenticodeResult:
    """调用 Windows WinVerifyTrust 校验 PE/EXE 的 Authenticode 签名链，并可选钉扎发布者指纹。"""
    if sys.platform != "win32":
        return AuthenticodeResult(
            trusted=False,
            status_code=-1,
            message="非 Windows 平台不支持 WinVerifyTrust Authenticode 校验。",
        )
    if not file_path.is_file():
        return AuthenticodeResult(
            trusted=False,
            status_code=-2,
            message=f"待校验文件不存在：{file_path}",
        )

    # WINTRUST_ACTION_GENERIC_VERIFY_V2 = {00AAC56B-CD44-11d0-8CC2-00C04FC295EE}
    action_guid = _GUID(
        0x00AAC56B,
        0xCD44,
        0x11D0,
        (ctypes.c_ubyte * 8)(0x8C, 0xC2, 0x00, 0xC0, 0x4F, 0xC2, 0x95, 0xEE),
    )

    file_info = _WinTrustFileInfo(
        cbStruct=ctypes.sizeof(_WinTrustFileInfo),
        pcwszFilePath=str(file_path.resolve()),
        hFile=None,
        pgKnownSubject=None,
    )
    trust_data = _WinTrustData(
        cbStruct=ctypes.sizeof(_WinTrustData),
        pPolicyCallbackData=None,
        pSIPClientData=None,
        dwUIChoice=2,  # WTD_UI_NONE
        fdwRevocationChecks=0,  # WTD_REVOKE_NONE（离线兼容，不阻断无网校验）
        dwUnionChoice=1,  # WTD_CHOICE_FILE
        union=_WinTrustDataUnion(pFile=ctypes.pointer(file_info)),
        dwStateAction=1,  # WTD_STATEACTION_VERIFY
        hWVTStateData=None,
        pwszURLReference=None,
        dwProvFlags=0x00000010,  # WTD_SAFER_FLAG
        dwUIContext=0,
        pSignatureSettings=None,
    )

    wintrust = ctypes.windll.wintrust
    wintrust.WinVerifyTrust.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    wintrust.WinVerifyTrust.restype = ctypes.c_long

    try:
        status = int(
            wintrust.WinVerifyTrust(
                None,
                ctypes.byref(action_guid),
                ctypes.byref(trust_data),
            )
        )
    finally:
        trust_data.dwStateAction = 2  # WTD_STATEACTION_CLOSE
        wintrust.WinVerifyTrust(None, ctypes.byref(action_guid), ctypes.byref(trust_data))

    if status != 0:
        return AuthenticodeResult(
            trusted=False,
            status_code=status,
            message=(
                f"Authenticode 代码签名未通过校验（WinVerifyTrust=0x{status & 0xFFFFFFFF:08X}）。"
            ),
        )

    signer_subject, signer_thumb = _extract_authenticode_signer_info(file_path)
    if expected_thumbprint_sha256 is not None:
        want = expected_thumbprint_sha256.strip().lower()
        if not signer_thumb or signer_thumb.lower() != want:
            return AuthenticodeResult(
                trusted=False,
                status_code=-3,
                message="Authenticode 签名证书 SHA-256 指纹与预期发布者不匹配。",
                signer_subject=signer_subject,
                signer_thumbprint_sha256=signer_thumb,
            )
    if expected_subject_substring is not None:
        want_sub = expected_subject_substring.strip().lower()
        if not signer_subject or want_sub not in signer_subject.lower():
            return AuthenticodeResult(
                trusted=False,
                status_code=-4,
                message="Authenticode 签名主体 Subject 与预期发布者不匹配。",
                signer_subject=signer_subject,
                signer_thumbprint_sha256=signer_thumb,
            )

    return AuthenticodeResult(
        trusted=True,
        status_code=0,
        message="Authenticode 代码签名有效。",
        signer_subject=signer_subject,
        signer_thumbprint_sha256=signer_thumb,
    )
