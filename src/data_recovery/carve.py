"""文件头 carving：从文件/目录（备份、镜像、未分配空间导出等）中
按签名恢复 JPEG / PNG / MP4 / PDF / ZIP。

能力边界：只做签名匹配与尾标截取。碎片化存储、被覆盖、加密的
文件恢复不了；MP4 只按 box 结构取完整 moov/mdat 链，截断的
视频可能无法播放。恢复结果需人工核对。
"""
from __future__ import annotations

import struct
from pathlib import Path

_SIGNATURES = [
    # (扩展名, 头签名, 尾签名或 None)
    ("jpg", b"\xff\xd8\xff", b"\xff\xd9"),
    ("png", b"\x89PNG\r\n\x1a\n", b"IEND\xaeB`\x82"),
    ("pdf", b"%PDF-", b"%%EOF"),
    ("zip", b"PK\x03\x04", b"PK\x05\x06"),  # 尾为 EOCD 起始，后面还有 18+ 字节
]


def _carve_zip(data: bytes, start: int) -> int | None:
    """返回 ZIP 结束偏移（EOCD + 22 + 注释长），找不到返回 None。"""
    eocd = data.find(b"PK\x05\x06", start)
    if eocd == -1 or eocd + 22 > len(data):
        return None
    comment_len = struct.unpack_from("<H", data, eocd + 20)[0]
    return eocd + 22 + comment_len


def _carve_mp4(data: bytes, start: int) -> int | None:
    """start 指向 ftyp 前的 box size 字段。逐 box 走完返回结束偏移。"""
    pos = start
    while pos + 8 <= len(data):
        size = struct.unpack_from(">I", data, pos)[0]
        if size < 8 or pos + size > len(data):
            return pos if pos > start else None
        pos += size
        # 下一个 box 类型应为可打印 ASCII，否则认为结束
        if pos + 8 <= len(data):
            nxt = data[pos + 4:pos + 8]
            if not all(0x20 <= b < 0x7F for b in nxt):
                break
    return pos if pos > start else None


def carve_bytes(data: bytes) -> list[tuple[str, int, bytes]]:
    """在一段字节中找出所有可恢复文件，返回 (扩展名, 起始偏移, 内容)。"""
    results: list[tuple[str, int, bytes]] = []
    claimed: list[tuple[int, int]] = []

    def overlaps(s: int, e: int) -> bool:
        return any(s < ce and e > cs for cs, ce in claimed)

    for ext, head, tail in _SIGNATURES:
        pos = 0
        while True:
            start = data.find(head, pos)
            if start == -1:
                break
            if ext == "zip":
                end = _carve_zip(data, start)
            else:
                t = data.find(tail, start + len(head))
                end = t + len(tail) if t != -1 else None
            if end and end > start and not overlaps(start, end):
                results.append((ext, start, data[start:end]))
                claimed.append((start, end))
                pos = end
            else:
                pos = start + 1

    # MP4：ftyp 出现在偏移 4 处，box 起点在它前面 4 字节
    pos = 0
    while True:
        idx = data.find(b"ftyp", pos)
        if idx == -1:
            break
        start = idx - 4
        if start >= 0:
            end = _carve_mp4(data, start)
            if end and not overlaps(start, end):
                results.append(("mp4", start, data[start:end]))
                claimed.append((start, end))
                pos = end
                continue
        pos = idx + 4

    results.sort(key=lambda r: r[1])
    return results


def carve_path(src: str | Path, out_dir: str | Path) -> dict:
    """对单个文件或目录（递归）做 carving，恢复文件写入 out_dir。

    返回报告：扫描文件数、恢复数、按类型计数、恢复文件清单。
    """
    src = Path(src)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    files = [src] if src.is_file() else sorted(p for p in src.rglob("*") if p.is_file())
    report: dict = {"scanned_files": 0, "recovered": 0, "by_type": {}, "files": []}
    counter = 0
    for f in files:
        try:
            data = f.read_bytes()
        except OSError:
            continue
        report["scanned_files"] += 1
        for ext, offset, blob in carve_bytes(data):
            counter += 1
            name = f"recovered_{counter:04d}.{ext}"
            (out / name).write_bytes(blob)
            report["recovered"] += 1
            report["by_type"][ext] = report["by_type"].get(ext, 0) + 1
            report["files"].append(
                {"file": name, "source": str(f), "offset": offset, "size": len(blob)}
            )
    return report
