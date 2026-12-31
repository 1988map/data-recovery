"""Module 1: Streaming backup extractor for MIUI .bak, Android .ab, and iOS placeholder.

Pure Python standard library implementation (zero external dependencies).
Supports O(1)-memory tar index seeking for uncompressed backups so multi-GB
archives do not need full disk extraction.
"""

from __future__ import annotations

import io
import os
import tarfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Sequence

# Default target filenames/suffixes needed for WeChat key derivation & recovery.
DEFAULT_KEY_TARGETS: tuple[str, ...] = (
    "sp/auth_info_key_prefs.xml",
    "sp/system_config_prefs.xml",
    "f/KeyInfo.bin",
    "r/MicroMsg/CompatibleInfo.cfg",
    "f/mmkv/system_config_prefs",
    "f/mmkv/mmkv.default",
    "f/mmkv/com.tencent.mm_preferences",
)

DEFAULT_DB_TARGETS: tuple[str, ...] = (
    "EnMicroMsg.db",
    "EnMicroMsg.db-wal",
    "EnMicroMsg.db-shm",
    "SnsMicroMsg.db",
    "SnsMicroMsg.db-wal",
)


@dataclass(frozen=True)
class BackupHeader:
    """Parsed header metadata for a MIUI .bak or Android .ab backup file."""

    kind: str  # "miui_bak" | "android_ab"
    android_version: int
    compressed: bool
    encryption: str
    payload_offset: int
    miui_version: int | None = None
    package_name: str | None = None


@dataclass(frozen=True)
class ExtractionResult:
    """Summary returned after streaming extraction."""

    header: BackupHeader
    total_entries_scanned: int
    extracted_files: list[Path]


def _read_line_bytes(stream: io.BufferedReader, max_len: int = 1024) -> bytes:
    line = stream.readline(max_len)
    if not line:
        raise ValueError("Unexpected EOF while reading backup header")
    return line.rstrip(b"\r\n")


def inspect_backup_header(path: str | Path) -> BackupHeader:
    """Inspect a MIUI .bak or Android .ab header and locate the payload offset.

    MIUI BACKUP v2 layout (typical 66-byte header on HyperOS 4):
        MIUI BACKUP\\n
        2\\n
        <package_and_display_name>\\n
        <feature_code>\\n
        <flag>\\n
        ANDROID BACKUP\\n
        <android_ab_version>\\n
        <compressed: 0|1>\\n
        <encryption: none|AES-256>\\n
        <tar or zlib-compressed tar stream>

    Standard Android .ab layout:
        ANDROID BACKUP\\n
        <android_ab_version>\\n
        <compressed: 0|1>\\n
        <encryption: none|AES-256>\\n
        <tar or zlib-compressed tar stream>
    """
    path = Path(path)
    with path.open("rb") as f:
        first = _read_line_bytes(f)
        miui_version: int | None = None
        package_name: str | None = None

        if first == b"MIUI BACKUP":
            kind = "miui_bak"
            ver_line = _read_line_bytes(f)
            miui_version = int(ver_line.decode("ascii"))
            pkg_line = _read_line_bytes(f)
            package_name = pkg_line.decode("utf-8", errors="replace")
            # Advance up to 8 lines looking for the embedded ANDROID BACKUP marker.
            found_ab = False
            for _ in range(8):
                ln = _read_line_bytes(f)
                if ln == b"ANDROID BACKUP":
                    found_ab = True
                    break
            if not found_ab:
                raise ValueError("MIUI BACKUP header missing embedded ANDROID BACKUP marker")
        elif first == b"ANDROID BACKUP":
            kind = "android_ab"
        else:
            raise ValueError(
                f"Unsupported backup magic: {first!r}. Expected 'MIUI BACKUP' or 'ANDROID BACKUP'."
            )

        ab_ver = int(_read_line_bytes(f).decode("ascii"))
        comp_flag = int(_read_line_bytes(f).decode("ascii"))
        enc_mode = _read_line_bytes(f).decode("ascii")
        payload_offset = f.tell()

        return BackupHeader(
            kind=kind,
            android_version=ab_ver,
            compressed=bool(comp_flag),
            encryption=enc_mode,
            payload_offset=payload_offset,
            miui_version=miui_version,
            package_name=package_name,
        )


def _safe_join(base_dir: Path, member_name: str) -> Path:
    """Safely map a tar member path under base_dir, rejecting path traversal."""
    norm = member_name.replace("\\", "/").lstrip("/")
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError(f"Refusing unsafe tar path: {member_name!r}")
    dest = base_dir.joinpath(*parts)
    base_resolved = base_dir.resolve()
    dest_resolved = dest.resolve()
    if base_resolved != dest_resolved and base_resolved not in dest_resolved.parents:
        raise ValueError(f"Target path escapes output directory: {member_name!r}")
    return dest


def _matches_targets(member_name: str, targets: Sequence[str]) -> bool:
    norm = member_name.replace("\\", "/").lower()
    for t in targets:
        tl = t.replace("\\", "/").lower()
        if norm.endswith("/" + tl) or norm == tl or norm.endswith(tl):
            return True
    return False


def _parse_tar_size(field: bytes) -> int:
    """Parse POSIX octal or GNU base-256 size field (12 bytes)."""
    if not field:
        return 0
    if field[0] & 0x80:
        val = 0
        for b in field[1:]:
            val = (val << 8) | b
        return val
    s = field.split(b"\x00", 1)[0].strip()
    if not s:
        return 0
    return int(s, 8)


def _read_cstr(buf: bytes) -> str:
    return buf.split(b"\x00", 1)[0].decode("utf-8", errors="replace")


def _stream_extract_uncompressed_tar(
    stream: io.BufferedReader,
    out_dir: Path,
    targets: Sequence[str],
    max_file_size: int | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
) -> tuple[int, list[Path]]:
    """Seek-based streaming extractor for uncompressed POSIX ustar archives."""
    extracted: list[Path] = []
    scanned = 0
    pending_long_name: str | None = None
    chunk_size = 1024 * 1024  # 1 MiB

    while True:
        header = stream.read(512)
        if len(header) < 512 or header == b"\x00" * 512:
            break

        raw_name = _read_cstr(header[0:100])
        prefix = _read_cstr(header[345:500])
        name = f"{prefix}/{raw_name}" if prefix else raw_name
        if pending_long_name is not None:
            name = pending_long_name
            pending_long_name = None

        typeflag = header[156:157]
        size = _parse_tar_size(header[124:136])
        padded = ((size + 511) // 512) * 512
        scanned += 1

        if typeflag == b"L":  # GNU longname extension
            name_bytes = stream.read(size)
            pending_long_name = name_bytes.rstrip(b"\x00").decode("utf-8", errors="replace")
            if padded > size:
                stream.seek(padded - size, os.SEEK_CUR)
            continue

        if typeflag in (b"x", b"g"):  # PAX extended header
            pax_bytes = stream.read(size)
            if padded > size:
                stream.seek(padded - size, os.SEEK_CUR)
            # Parse optional PAX path= record for next entry
            if typeflag == b"x":
                for line in pax_bytes.split(b"\n"):
                    parts = line.split(b" ", 1)
                    if len(parts) == 2 and parts[1].startswith(b"path="):
                        pending_long_name = parts[1][5:].decode("utf-8", errors="replace")
            continue

        is_regular = typeflag in (b"0", b"\x00", b"")
        if is_regular and size > 0 and _matches_targets(name, targets):
            if max_file_size is not None and size > max_file_size:
                stream.seek(padded, os.SEEK_CUR)
                continue
            dest = _safe_join(out_dir, name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("wb") as out_f:
                remaining = size
                while remaining > 0:
                    buf = stream.read(min(chunk_size, remaining))
                    if not buf:
                        break
                    out_f.write(buf)
                    remaining -= len(buf)
            if padded > size:
                stream.seek(padded - size, os.SEEK_CUR)
            extracted.append(dest)
            if progress_cb:
                progress_cb(scanned, name)
        else:
            if padded > 0:
                stream.seek(padded, os.SEEK_CUR)

    return scanned, extracted


class _ZlibReadStream(io.RawIOBase):
    """Streaming zlib decompressor file-like wrapper for compressed .ab/.bak payloads."""

    def __init__(self, raw_stream: io.BufferedReader, chunk_size: int = 256 * 1024) -> None:
        self._raw = raw_stream
        self._decomp = zlib.decompressobj()
        self._buf = bytearray()
        self._chunk_size = chunk_size
        self._eof = False

    def readable(self) -> bool:
        return True

    def readinto(self, b: bytearray | memoryview) -> int:
        data = self.read(len(b))
        n = len(data)
        b[:n] = data
        return n

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunks = [bytes(self._buf)]
            self._buf.clear()
            while not self._eof:
                data = self._raw.read(self._chunk_size)
                if not data:
                    chunks.append(self._decomp.flush())
                    self._eof = True
                else:
                    chunks.append(self._decomp.decompress(data))
            return b"".join(chunks)

        while len(self._buf) < size and not self._eof:
            data = self._raw.read(self._chunk_size)
            if not data:
                self._buf.extend(self._decomp.flush())
                self._eof = True
            else:
                self._buf.extend(self._decomp.decompress(data))

        out = bytes(self._buf[:size])
        del self._buf[:size]
        return out


def _stream_extract_compressed_tar(
    stream: io.BufferedReader,
    out_dir: Path,
    targets: Sequence[str],
    max_file_size: int | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
) -> tuple[int, list[Path]]:
    """Streaming extractor for zlib-compressed tar payloads."""
    extracted: list[Path] = []
    scanned = 0
    zstream = io.BufferedReader(_ZlibReadStream(stream))
    with tarfile.open(fileobj=zstream, mode="r|") as tf:
        for member in tf:
            scanned += 1
            if not member.isfile() or member.size <= 0:
                continue
            if not _matches_targets(member.name, targets):
                continue
            if max_file_size is not None and member.size > max_file_size:
                continue
            dest = _safe_join(out_dir, member.name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                continue
            with src, dest.open("wb") as out_f:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    out_f.write(chunk)
            extracted.append(dest)
            if progress_cb:
                progress_cb(scanned, member.name)
    return scanned, extracted


def extract_backup(
    backup_path: str | Path,
    out_dir: str | Path,
    targets: Iterable[str] | None = None,
    include_main_db: bool = True,
    max_file_size: int | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
) -> ExtractionResult:
    """Stream-extract selected WeChat files from a MIUI .bak or Android .ab archive.

    Args:
        backup_path: Path to .bak or .ab file.
        out_dir: Destination directory for extracted files.
        targets: Custom list of suffix/filename patterns; defaults to key + DB files.
        include_main_db: When targets is None, whether to include large DB files
            (EnMicroMsg.db, SnsMicroMsg.db, etc.) in addition to key config files.
        max_file_size: Optional byte cap per extracted file.
        progress_cb: Optional callback invoked as progress_cb(scanned_count, name).
    """
    backup_path = Path(backup_path)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    header = inspect_backup_header(backup_path)
    if header.encryption.lower() != "none":
        raise NotImplementedError(
            f"Encrypted backup ({header.encryption!r}) is not supported yet; "
            "only unencrypted ('none') backups are currently implemented."
        )

    if targets is None:
        target_list = list(DEFAULT_KEY_TARGETS)
        if include_main_db:
            target_list.extend(DEFAULT_DB_TARGETS)
    else:
        target_list = list(targets)

    with backup_path.open("rb", buffering=4 * 1024 * 1024) as f:
        f.seek(header.payload_offset, os.SEEK_SET)
        if header.compressed:
            scanned, files = _stream_extract_compressed_tar(
                f, out_dir, target_list, max_file_size=max_file_size, progress_cb=progress_cb
            )
        else:
            scanned, files = _stream_extract_uncompressed_tar(
                f, out_dir, target_list, max_file_size=max_file_size, progress_cb=progress_cb
            )

    return ExtractionResult(
        header=header,
        total_entries_scanned=scanned,
        extracted_files=files,
    )


def extract_miui_bak(
    bak_path: str | Path,
    out_dir: str | Path,
    targets: Iterable[str] | None = None,
    include_main_db: bool = True,
    max_file_size: int | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
) -> ExtractionResult:
    """Extract target files from a Xiaomi MIUI/HyperOS .bak backup."""
    header = inspect_backup_header(bak_path)
    if header.kind != "miui_bak":
        raise ValueError(f"Expected MIUI .bak archive, got {header.kind!r}")
    return extract_backup(
        bak_path,
        out_dir,
        targets=targets,
        include_main_db=include_main_db,
        max_file_size=max_file_size,
        progress_cb=progress_cb,
    )


def extract_android_ab(
    ab_path: str | Path,
    out_dir: str | Path,
    targets: Iterable[str] | None = None,
    include_main_db: bool = True,
    max_file_size: int | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
) -> ExtractionResult:
    """Extract target files from a standard Android Backup (.ab) archive."""
    header = inspect_backup_header(ab_path)
    if header.kind != "android_ab":
        raise ValueError(f"Expected standard Android .ab archive, got {header.kind!r}")
    return extract_backup(
        ab_path,
        out_dir,
        targets=targets,
        include_main_db=include_main_db,
        max_file_size=max_file_size,
        progress_cb=progress_cb,
    )


class IOSBackupExtractor:
    """Placeholder interface for iOS iTunes/Finder backup extraction (NOT YET TESTED).

    Planned implementation notes for future contributors:
    - Read unencrypted iOS backup `Manifest.db` (SQLite) table `Files`
      filtering `domain = 'AppDomain-com.tencent.xin'`.
    - Map `fileID` (SHA-1 hash) to `<backup_dir>/<fileID[:2]>/<fileID>`.
    - Extract `Documents/<md5_uin>/DB/WCDB_Contact.sqlite` and `MM.sqlite`
      (note: iOS WeChat SQLite files in unencrypted iTunes backups are typically
      not SQLCipher-encrypted once restored from iOS Data Protection).
    """

    STATUS = "PLACEHOLDER_UNTESTED"

    def __init__(self, backup_dir: str | Path) -> None:
        self.backup_dir = Path(backup_dir)

    def extract(self, out_dir: str | Path) -> ExtractionResult:
        raise NotImplementedError(
            "IOSBackupExtractor is an untested interface placeholder. "
            "See class docstring for Manifest.db mapping plan."
        )


def extract_ios_backup(backup_dir: str | Path, out_dir: str | Path) -> ExtractionResult:
    """Convenience wrapper for IOSBackupExtractor (placeholder, untested)."""
    return IOSBackupExtractor(backup_dir).extract(out_dir)
