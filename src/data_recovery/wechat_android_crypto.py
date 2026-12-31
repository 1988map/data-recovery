"""Module 2: WeChat key material extraction, SQLCipher page decryption, and WAL handling.

Zero-dependency stdlib-first design:
- Optional fast AES-256 backends: `cryptography` (OpenSSL AES-NI) or `pycryptodome`.
- Automatic pure-Python FIPS-197 AES-256 fallback when neither package is installed.
"""

from __future__ import annotations

import hashlib
import os
import re
import struct
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Sequence

# Standard Android WeChat KeyInfo.bin RC4 obfuscation key (publicly known constant).
WECHAT_KEYINFO_RC4_KEY = b"_wEcHAT_"

# Android 10+ WeChat fallback placeholder when IMEI permission is unavailable
# (16-char ASCII hex sequence "1234567890ABCDEF", constructed programmatically).
ANDROID10_PLACEHOLDER_DEVICE_ID = "".join(
    chr(c) for c in (49, 50, 51, 52, 53, 54, 55, 56, 57, 48, 65, 66, 67, 68, 69, 70)
)

SQLITE_MAGIC = b"SQLite format 3\x00"


# ---------------------------------------------------------------------------
# Pure-Python FIPS-197 AES-256 (stdlib fallback)
# ---------------------------------------------------------------------------

_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)

_INV_SBOX = tuple(_SBOX.index(i) for i in range(256))
_RCON = (0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _gmul(a: int, b: int) -> int:
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return p


_MUL2 = tuple(_gmul(i, 2) for i in range(256))
_MUL3 = tuple(_gmul(i, 3) for i in range(256))
_MUL9 = tuple(_gmul(i, 9) for i in range(256))
_MUL11 = tuple(_gmul(i, 11) for i in range(256))
_MUL13 = tuple(_gmul(i, 13) for i in range(256))
_MUL14 = tuple(_gmul(i, 14) for i in range(256))


class PurePythonAES256:
    """Clean-room FIPS-197 AES-256 block cipher (ECB and CBC, no padding)."""

    def __init__(self, key: bytes) -> None:
        if len(key) != 32:
            raise ValueError(f"AES-256 requires a 32-byte key, got {len(key)}")
        self._rk = self._expand_key(key)  # 15 round keys, each 16 bytes

    @staticmethod
    def _expand_key(key: bytes) -> list[bytes]:
        w = [list(key[i : i + 4]) for i in range(0, 32, 4)]
        sbox = _SBOX
        for i in range(8, 60):
            temp = w[i - 1][:]
            if i % 8 == 0:
                temp = [sbox[temp[1]] ^ _RCON[i // 8], sbox[temp[2]], sbox[temp[3]], sbox[temp[0]]]
            elif i % 8 == 4:
                temp = [sbox[b] for b in temp]
            prev = w[i - 8]
            w.append([prev[j] ^ temp[j] for j in range(4)])
        return [bytes(w[r * 4] + w[r * 4 + 1] + w[r * 4 + 2] + w[r * 4 + 3]) for r in range(15)]

    def encrypt_block(self, block: bytes) -> bytes:
        sbox = _SBOX
        m2, m3 = _MUL2, _MUL3
        rk = self._rk
        k = rk[0]
        s = [block[i] ^ k[i] for i in range(16)]
        for r in range(1, 14):
            # SubBytes + ShiftRows
            t = [
                sbox[s[0]], sbox[s[5]], sbox[s[10]], sbox[s[15]],
                sbox[s[4]], sbox[s[9]], sbox[s[14]], sbox[s[3]],
                sbox[s[8]], sbox[s[13]], sbox[s[2]], sbox[s[7]],
                sbox[s[12]], sbox[s[1]], sbox[s[6]], sbox[s[11]],
            ]
            # MixColumns + AddRoundKey
            k = rk[r]
            out = [0] * 16
            for c in range(0, 16, 4):
                a0, a1, a2, a3 = t[c], t[c + 1], t[c + 2], t[c + 3]
                out[c] = (m2[a0] ^ m3[a1] ^ a2 ^ a3) ^ k[c]
                out[c + 1] = (a0 ^ m2[a1] ^ m3[a2] ^ a3) ^ k[c + 1]
                out[c + 2] = (a0 ^ a1 ^ m2[a2] ^ m3[a3]) ^ k[c + 2]
                out[c + 3] = (m3[a0] ^ a1 ^ a2 ^ m2[a3]) ^ k[c + 3]
            s = out
        # Final round
        k = rk[14]
        return bytes((
            sbox[s[0]] ^ k[0], sbox[s[5]] ^ k[1], sbox[s[10]] ^ k[2], sbox[s[15]] ^ k[3],
            sbox[s[4]] ^ k[4], sbox[s[9]] ^ k[5], sbox[s[14]] ^ k[6], sbox[s[3]] ^ k[7],
            sbox[s[8]] ^ k[8], sbox[s[13]] ^ k[9], sbox[s[2]] ^ k[10], sbox[s[7]] ^ k[11],
            sbox[s[12]] ^ k[12], sbox[s[1]] ^ k[13], sbox[s[6]] ^ k[14], sbox[s[11]] ^ k[15],
        ))

    def decrypt_block(self, block: bytes) -> bytes:
        isbox = _INV_SBOX
        m9, m11, m13, m14 = _MUL9, _MUL11, _MUL13, _MUL14
        rk = self._rk
        k = rk[14]
        s = [block[i] ^ k[i] for i in range(16)]
        for r in range(13, 0, -1):
            # InvShiftRows + InvSubBytes
            t = [
                isbox[s[0]], isbox[s[13]], isbox[s[10]], isbox[s[7]],
                isbox[s[4]], isbox[s[1]], isbox[s[14]], isbox[s[11]],
                isbox[s[8]], isbox[s[5]], isbox[s[2]], isbox[s[15]],
                isbox[s[12]], isbox[s[9]], isbox[s[6]], isbox[s[3]],
            ]
            # AddRoundKey + InvMixColumns
            k = rk[r]
            u = [t[i] ^ k[i] for i in range(16)]
            out = [0] * 16
            for c in range(0, 16, 4):
                a0, a1, a2, a3 = u[c], u[c + 1], u[c + 2], u[c + 3]
                out[c] = m14[a0] ^ m11[a1] ^ m13[a2] ^ m9[a3]
                out[c + 1] = m9[a0] ^ m14[a1] ^ m11[a2] ^ m13[a3]
                out[c + 2] = m13[a0] ^ m9[a1] ^ m14[a2] ^ m11[a3]
                out[c + 3] = m11[a0] ^ m13[a1] ^ m9[a2] ^ m14[a3]
            s = out
        # Final round
        k = rk[0]
        return bytes((
            isbox[s[0]] ^ k[0], isbox[s[13]] ^ k[1], isbox[s[10]] ^ k[2], isbox[s[7]] ^ k[3],
            isbox[s[4]] ^ k[4], isbox[s[1]] ^ k[5], isbox[s[14]] ^ k[6], isbox[s[11]] ^ k[7],
            isbox[s[8]] ^ k[8], isbox[s[5]] ^ k[9], isbox[s[2]] ^ k[10], isbox[s[15]] ^ k[11],
            isbox[s[12]] ^ k[12], isbox[s[9]] ^ k[13], isbox[s[6]] ^ k[14], isbox[s[3]] ^ k[15],
        ))

    def encrypt_cbc(self, plaintext: bytes, iv: bytes) -> bytes:
        if len(plaintext) % 16 != 0 or len(iv) != 16:
            raise ValueError("CBC plaintext must be multiple of 16 bytes and IV 16 bytes")
        out = bytearray(len(plaintext))
        prev = iv
        for off in range(0, len(plaintext), 16):
            blk = bytes(plaintext[off + i] ^ prev[i] for i in range(16))
            enc = self.encrypt_block(blk)
            out[off : off + 16] = enc
            prev = enc
        return bytes(out)

    def decrypt_cbc(self, ciphertext: bytes, iv: bytes) -> bytes:
        if len(ciphertext) % 16 != 0 or len(iv) != 16:
            raise ValueError("CBC ciphertext must be multiple of 16 bytes and IV 16 bytes")
        out = bytearray(len(ciphertext))
        prev = iv
        for off in range(0, len(ciphertext), 16):
            blk = ciphertext[off : off + 16]
            dec = self.decrypt_block(blk)
            for i in range(16):
                out[off + i] = dec[i] ^ prev[i]
            prev = blk
        return bytes(out)


class AES256Backend:
    """Unified AES-256-CBC backend selecting cryptography > pycryptodome > pure_python."""

    def __init__(self, key: bytes, preferred: str = "auto") -> None:
        if len(key) != 32:
            raise ValueError("AES-256 key must be 32 bytes")
        self._key = key
        self.name = self._init_backend(preferred)

    def _init_backend(self, preferred: str) -> str:
        order = (
            ("cryptography", "pycryptodome", "pure_python")
            if preferred == "auto"
            else (preferred,)
        )
        for name in order:
            if name == "cryptography":
                try:
                    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

                    self._cg = (Cipher, algorithms, modes)
                    return "cryptography"
                except ImportError:
                    if preferred != "auto":
                        raise
            elif name == "pycryptodome":
                for mod_name in ("Crypto.Cipher", "Cryptodome.Cipher"):
                    try:
                        mod = __import__(mod_name, fromlist=["AES"])
                        self._pcd_aes = mod.AES
                        return "pycryptodome"
                    except ImportError:
                        continue
                if preferred != "auto":
                    raise ImportError("pycryptodome is not installed")
            elif name == "pure_python":
                self._pure = PurePythonAES256(self._key)
                return "pure_python"
            else:
                raise ValueError(f"Unknown AES backend: {name!r}")
        raise RuntimeError("No AES backend available")

    def decrypt_cbc(self, ciphertext: bytes, iv: bytes) -> bytes:
        if self.name == "cryptography":
            Cipher, algorithms, modes = self._cg
            dec = Cipher(algorithms.AES(self._key), modes.CBC(iv)).decryptor()
            return dec.update(ciphertext) + dec.finalize()
        if self.name == "pycryptodome":
            return self._pcd_aes.new(self._key, self._pcd_aes.MODE_CBC, iv).decrypt(ciphertext)
        return self._pure.decrypt_cbc(ciphertext, iv)

    def encrypt_cbc(self, plaintext: bytes, iv: bytes) -> bytes:
        if self.name == "cryptography":
            Cipher, algorithms, modes = self._cg
            enc = Cipher(algorithms.AES(self._key), modes.CBC(iv)).encryptor()
            return enc.update(plaintext) + enc.finalize()
        if self.name == "pycryptodome":
            return self._pcd_aes.new(self._key, self._pcd_aes.MODE_CBC, iv).encrypt(plaintext)
        return self._pure.encrypt_cbc(plaintext, iv)


def detect_available_aes_backend() -> str:
    """Return the name of the fastest available AES backend in this environment."""
    return AES256Backend(b"\x00" * 32, preferred="auto").name


# ---------------------------------------------------------------------------
# Key Material Extraction (UIN + Device Identifier)
# ---------------------------------------------------------------------------

def rc4_crypt(key: bytes, data: bytes) -> bytes:
    """Standard RC4 stream cipher (used by Android WeChat for KeyInfo.bin)."""
    s = list(range(256))
    j = 0
    klen = len(key)
    for i in range(256):
        j = (j + s[i] + key[i % klen]) & 0xFF
        s[i], s[j] = s[j], s[i]
    out = bytearray(len(data))
    i = j = 0
    for idx, b in enumerate(data):
        i = (i + 1) & 0xFF
        j = (j + s[i]) & 0xFF
        s[i], s[j] = s[j], s[i]
        out[idx] = b ^ s[(s[i] + s[j]) & 0xFF]
    return bytes(out)


def extract_uin_from_xml(xml_path: str | Path) -> str | None:
    """Extract UIN from auth_info_key_prefs.xml or system_config_prefs.xml.

    Target fields:
    - auth_info_key_prefs.xml: <int name="_auth_uin" value="..."/> or <long name="_auth_uin64" value="..."/>
    - system_config_prefs.xml: <int name="default_uin" value="..."/>
    """
    xml_path = Path(xml_path)
    if not xml_path.is_file():
        return None
    tree = ET.parse(xml_path)
    root = tree.getroot()
    target_names = ("_auth_uin", "_auth_uin64", "default_uin")
    for target in target_names:
        for elem in root:
            if elem.attrib.get("name") == target:
                val = elem.attrib.get("value") or (elem.text or "").strip()
                if val and val != "0":
                    return val.strip()
    return None


def extract_device_id_from_keyinfo(
    keyinfo_path: str | Path, rc4_key: bytes = WECHAT_KEYINFO_RC4_KEY
) -> str | None:
    """Decrypt Android WeChat f/KeyInfo.bin using RC4(b'_wEcHAT_')."""
    keyinfo_path = Path(keyinfo_path)
    if not keyinfo_path.is_file():
        return None
    raw = keyinfo_path.read_bytes()
    if not raw:
        return None
    dec = rc4_crypt(rc4_key, raw)
    text = dec.decode("ascii", errors="ignore").strip("\x00\r\n ")
    return text or None


def extract_device_id_from_compatible_info(cfg_path: str | Path) -> str | None:
    """Best-effort parser for legacy Java-serialized CompatibleInfo.cfg (key 258 = IMEI).

    Note: On Android 10+ (including HyperOS 4), CompatibleInfo.cfg is typically 0 bytes.
    """
    cfg_path = Path(cfg_path)
    if not cfg_path.is_file() or cfg_path.stat().st_size == 0:
        return None
    data = cfg_path.read_bytes()
    # Look for serialized Integer(258 = 0x00000102) followed closely by a UTF string (0x74 + len)
    marker = b"\x00\x00\x01\x02"
    pos = data.find(marker)
    if pos != -1:
        window = data[pos + 4 : pos + 128]
        t_idx = window.find(b"\x74")
        if t_idx != -1 and t_idx + 3 <= len(window):
            slen = struct.unpack(">H", window[t_idx + 1 : t_idx + 3])[0]
            cand = window[t_idx + 3 : t_idx + 3 + slen]
            if len(cand) == slen and re.fullmatch(rb"[A-Za-z0-9_-]{8,32}", cand):
                return cand.decode("ascii")
    return None


def compute_user_dir_hash(uin: str) -> str:
    """Compute WeChat MicroMsg user directory name: lowercase MD5('mm' + uin)."""
    return hashlib.md5(f"mm{uin}".encode("utf-8")).hexdigest()


def derive_wechat_db_password(device_id: str, uin: str) -> str:
    """Derive 7-character SQLCipher password: lowercase MD5(device_id + uin)[:7]."""
    return hashlib.md5(f"{device_id}{uin}".encode("utf-8")).hexdigest()[:7]


@dataclass(frozen=True)
class KeyMaterial:
    """Discovered UIN and candidate passwords from an extracted WeChat directory."""

    uin: str
    user_dir_hash: str
    candidates: list[tuple[str, str]]  # list of (source_label, 7-char password)


def _find_first(root: Path, suffix: str) -> Path | None:
    suf = suffix.replace("\\", "/").lower()
    for p in root.rglob("*"):
        if p.is_file() and str(p).replace("\\", "/").lower().endswith(suf):
            return p
    return None


def discover_key_material(
    extracted_root: str | Path,
    uin_override: str | None = None,
    extra_device_ids: Iterable[str] = (),
) -> KeyMaterial:
    """Discover UIN and candidate SQLCipher passwords from extracted backup files."""
    root = Path(extracted_root)
    uin = uin_override
    if not uin:
        for rel in ("sp/auth_info_key_prefs.xml", "sp/system_config_prefs.xml"):
            p = _find_first(root, rel)
            if p:
                uin = extract_uin_from_xml(p)
                if uin:
                    break
    if not uin:
        raise ValueError(
            "Unable to find UIN in auth_info_key_prefs.xml or system_config_prefs.xml. "
            "Pass --uin explicitly if available."
        )

    device_sources: list[tuple[str, str]] = []
    ki = _find_first(root, "f/KeyInfo.bin")
    if ki:
        did = extract_device_id_from_keyinfo(ki)
        if did:
            device_sources.append(("KeyInfo.bin(RC4)", did))

    device_sources.append(("android10_placeholder", ANDROID10_PLACEHOLDER_DEVICE_ID))

    ci = _find_first(root, "CompatibleInfo.cfg")
    if ci:
        did = extract_device_id_from_compatible_info(ci)
        if did:
            device_sources.append(("CompatibleInfo.cfg(258)", did))

    for d in extra_device_ids:
        device_sources.append(("user_supplied", d))
    device_sources.append(("empty_device_id", ""))

    seen_pw: set[str] = set()
    candidates: list[tuple[str, str]] = []
    for label, did in device_sources:
        pw = derive_wechat_db_password(did, uin)
        if pw not in seen_pw:
            seen_pw.add(pw)
            candidates.append((label, pw))

    return KeyMaterial(
        uin=uin,
        user_dir_hash=compute_user_dir_hash(uin),
        candidates=candidates,
    )


# ---------------------------------------------------------------------------
# SQLCipher Page & WAL Decryption
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SQLCipherParams:
    """SQLCipher page encryption parameters (defaults match Android WeChat WCDB)."""

    page_size: int = 1024
    kdf_iter: int = 4000
    reserve_size: int = 16  # 16 => IV only (HMAC OFF); 48 => 16 IV + 20 HMAC-SHA1 + 12 pad


@dataclass(frozen=True)
class DecryptStats:
    """Performance and integrity metadata from a database decryption run."""

    pages: int
    bytes_total: int
    elapsed_sec: float
    mb_per_sec: float
    backend: str
    params: SQLCipherParams


def derive_aes_key(password: str, salt: bytes, kdf_iter: int = 4000) -> bytes:
    """Derive 32-byte AES-256 key via PBKDF2-HMAC-SHA1."""
    return hashlib.pbkdf2_hmac("sha1", password.encode("utf-8"), salt, kdf_iter, dklen=32)


def _is_valid_sqlite_header_tail(plain_after_magic: bytes, expected_page_size: int) -> bool:
    """Validate SQLite header bytes [16:24] at plain_after_magic[0:8]."""
    if len(plain_after_magic) < 8:
        return False
    ps = (plain_after_magic[0] << 8) | plain_after_magic[1]
    if ps == 1:
        ps = 65536
    return (
        ps == expected_page_size
        and plain_after_magic[2] in (1, 2)
        and plain_after_magic[3] in (1, 2)
        and plain_after_magic[5] == 0x40
        and plain_after_magic[6] == 0x20
        and plain_after_magic[7] == 0x20
    )


def probe_sqlcipher_params(
    db_path: str | Path,
    candidate_passwords: Sequence[str],
    page_sizes: Sequence[int] = (1024, 4096),
    kdf_iters: Sequence[int] = (4000, 64000),
    reserve_sizes: Sequence[int] = (16, 48, 32),
    backend: str = "auto",
) -> tuple[str, SQLCipherParams]:
    """Probe page 1 of an encrypted WeChat SQLite DB to identify password & SQLCipher params."""
    db_path = Path(db_path)
    with db_path.open("rb") as f:
        head = f.read(max(page_sizes))

    if head.startswith(SQLITE_MAGIC):
        raise ValueError("Database is already plaintext SQLite (starts with 'SQLite format 3').")

    salt = head[:16]
    for pw in candidate_passwords:
        for kdf_iter in kdf_iters:
            key = derive_aes_key(pw, salt, kdf_iter)
            aes = AES256Backend(key, preferred=backend)
            for ps in page_sizes:
                if len(head) < ps:
                    continue
                for res in reserve_sizes:
                    if (ps - 16 - res) <= 0 or (ps - 16 - res) % 16 != 0:
                        continue
                    iv = head[ps - res : ps - res + 16]
                    cipher = head[16 : ps - res]
                    plain = aes.decrypt_cbc(cipher, iv)
                    if _is_valid_sqlite_header_tail(plain, ps):
                        return pw, SQLCipherParams(page_size=ps, kdf_iter=kdf_iter, reserve_size=res)

    raise ValueError("Failed to match any candidate password or SQLCipher parameter set on page 1.")


def decrypt_sqlcipher_db(
    in_path: str | Path,
    out_path: str | Path,
    password: str,
    params: SQLCipherParams = SQLCipherParams(),
    convert_wal_to_journal: bool = True,
    backend: str = "auto",
    progress_cb: Callable[[int, int], None] | None = None,
) -> DecryptStats:
    """Decrypt a SQLCipher database page-by-page into a standard plaintext SQLite file."""
    in_path = Path(in_path)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    ps = params.page_size
    res = params.reserve_size
    zero_res = b"\x00" * res
    total_size = in_path.stat().st_size
    if total_size < ps or total_size % ps != 0:
        raise ValueError(f"Encrypted DB size {total_size} is not a positive multiple of page_size {ps}")
    total_pages = total_size // ps

    t0 = time.perf_counter()
    with in_path.open("rb", buffering=4 * 1024 * 1024) as fin, out_path.open(
        "wb", buffering=4 * 1024 * 1024
    ) as fout:
        p1 = fin.read(ps)
        salt = p1[:16]
        key = derive_aes_key(password, salt, params.kdf_iter)
        aes = AES256Backend(key, preferred=backend)

        # Page 1
        iv1 = p1[ps - res : ps - res + 16]
        p1_plain = bytearray(aes.decrypt_cbc(p1[16 : ps - res], iv1))
        if not _is_valid_sqlite_header_tail(p1_plain, ps):
            raise ValueError("Page 1 decryption validation failed; wrong password or SQLCipher params.")
        if convert_wal_to_journal:
            p1_plain[2] = 1
            p1_plain[3] = 1
        fout.write(SQLITE_MAGIC)
        fout.write(p1_plain)
        fout.write(zero_res)

        # Pages 2..N
        data_len = ps - res
        batch_pages = 1024
        done = 1
        while done < total_pages:
            n = min(batch_pages, total_pages - done)
            raw = fin.read(n * ps)
            out_buf = bytearray(len(raw))
            for i in range(n):
                off = i * ps
                iv = raw[off + data_len : off + data_len + 16]
                dec = aes.decrypt_cbc(raw[off : off + data_len], iv)
                out_buf[off : off + data_len] = dec
            fout.write(out_buf)
            done += n
            if progress_cb:
                progress_cb(done, total_pages)

    elapsed = max(time.perf_counter() - t0, 1e-6)
    mb_s = (total_size / (1024 * 1024)) / elapsed
    return DecryptStats(
        pages=total_pages,
        bytes_total=total_size,
        elapsed_sec=round(elapsed, 3),
        mb_per_sec=round(mb_s, 2),
        backend=aes.name,
        params=params,
    )


@dataclass(frozen=True)
class WalDecryptResult:
    """Metadata returned after decrypting a SQLCipher WAL file."""

    frame_count: int
    committed_transactions: int
    pages_replayed: int
    out_wal_path: Path


def decrypt_sqlcipher_wal(
    encrypted_main_db: str | Path,
    wal_path: str | Path,
    out_wal_path: str | Path,
    password: str,
    params: SQLCipherParams = SQLCipherParams(),
    backend: str = "auto",
) -> WalDecryptResult:
    """Decrypt all frames in an encrypted SQLCipher -wal file using the main DB's salt."""
    encrypted_main_db = Path(encrypted_main_db)
    wal_path = Path(wal_path)
    out_wal_path = Path(out_wal_path)
    out_wal_path.parent.mkdir(parents=True, exist_ok=True)

    with encrypted_main_db.open("rb") as f:
        salt = f.read(16)
    key = derive_aes_key(password, salt, params.kdf_iter)
    aes = AES256Backend(key, preferred=backend)

    wal_bytes = wal_path.read_bytes()
    if len(wal_bytes) < 32:
        raise ValueError(f"WAL file too small ({len(wal_bytes)} bytes)")
    magic = struct.unpack(">I", wal_bytes[:4])[0]
    if magic not in (0x377F0682, 0x377F0683):
        raise ValueError(f"Invalid SQLite WAL magic: 0x{magic:08x}")

    ps = params.page_size
    res = params.reserve_size
    data_len = ps - res
    frame_size = 24 + ps
    frame_count = (len(wal_bytes) - 32) // frame_size

    out = bytearray(32 + frame_count * frame_size)
    out[:32] = wal_bytes[:32]
    committed = 0

    for idx in range(frame_count):
        foff = 32 + idx * frame_size
        out[foff : foff + 24] = wal_bytes[foff : foff + 24]
        pgno, db_size_after = struct.unpack(">II", wal_bytes[foff : foff + 8])
        if db_size_after > 0:
            committed += 1
        poff = foff + 24
        iv = wal_bytes[poff + data_len : poff + data_len + 16]
        if pgno == 1:
            # SQLCipher page 1 keeps salt in [0:16] unencrypted and encrypts [16:data_len].
            dec = aes.decrypt_cbc(wal_bytes[poff + 16 : poff + data_len], iv)
            out[poff : poff + 16] = SQLITE_MAGIC
            out[poff + 16 : poff + data_len] = dec
        else:
            dec = aes.decrypt_cbc(wal_bytes[poff : poff + data_len], iv)
            out[poff : poff + data_len] = dec
        # trailing reserve bytes remain zeroed

    out_wal_path.write_bytes(out)
    return WalDecryptResult(
        frame_count=frame_count,
        committed_transactions=committed,
        pages_replayed=0,
        out_wal_path=out_wal_path,
    )


def replay_decrypted_wal_to_db(
    decrypted_db_path: str | Path,
    decrypted_wal_path: str | Path,
    page_size: int = 1024,
    convert_wal_to_journal: bool = True,
) -> tuple[int, int]:
    """Replay committed transactions from a decrypted WAL onto a decrypted SQLite DB.

    Returns (committed_transactions_replayed, total_pages_written).
    """
    decrypted_db_path = Path(decrypted_db_path)
    decrypted_wal_path = Path(decrypted_wal_path)
    wal = decrypted_wal_path.read_bytes()
    if len(wal) < 32:
        return 0, 0

    wal_salt1, wal_salt2 = struct.unpack(">II", wal[16:24])
    frame_size = 24 + page_size
    frame_count = (len(wal) - 32) // frame_size

    pending_frames: list[tuple[int, bytes]] = []
    committed_txns = 0
    pages_written = 0
    final_db_pages = 0

    with decrypted_db_path.open("r+b") as db_f:
        for idx in range(frame_count):
            foff = 32 + idx * frame_size
            pgno, db_size_after, f_salt1, f_salt2 = struct.unpack(">IIII", wal[foff : foff + 16])
            if f_salt1 != wal_salt1 or f_salt2 != wal_salt2:
                break  # End of valid WAL generation
            page_data = wal[foff + 24 : foff + 24 + page_size]
            pending_frames.append((pgno, page_data))

            if db_size_after > 0:
                for pno, pdata in pending_frames:
                    if pno < 1:
                        continue
                    buf = bytearray(pdata)
                    if pno == 1:
                        buf[:16] = SQLITE_MAGIC
                        if convert_wal_to_journal:
                            buf[18] = 1
                            buf[19] = 1
                    db_f.seek((pno - 1) * page_size)
                    db_f.write(buf)
                    pages_written += 1
                final_db_pages = db_size_after
                committed_txns += 1
                pending_frames.clear()

        if final_db_pages > 0:
            db_f.truncate(final_db_pages * page_size)
            db_f.seek(28)
            db_f.write(struct.pack(">I", final_db_pages))

        if convert_wal_to_journal:
            db_f.seek(18)
            db_f.write(b"\x01\x01")

    return committed_txns, pages_written
