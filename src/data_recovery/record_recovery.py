"""SQLite 记录级已删除恢复（v0.2）。

在未加密 SQLite 库文件中解析残留的完整记录 cell，来源包括：
- 未分配空间：btree 页内 cell 指针数组与 cell 内容区之间的空隙，
  删除位于内容区起始处的行、或页整理（defragment）后，旧 cell
  常完整残留于此；
- freeblock（空闲块）：删除行形成的空闲块链。每个被删 cell 的前
  4 字节会被空闲块头（下一块指针+块大小）覆盖，payload 长度、
  rowid 与记录头前部丢失；本工具按表结构重构记录头（残存的
  serial 类型尾部 + 字段值长度严丝合缝校验），恢复字段值，
  但 rowid 通常已丢失，置信度标「中」；
- freelist 空闲页：删表、btree 合并等释放的整页，旧 btree 页
  内容基本原样保留（trunk 页头部会被 freelist 链信息覆盖）；
- WAL 文件：同目录下的 ``<db>-wal`` 中旧版本页镜像里，被删行
  在旧页中可能仍是完整 cell；
- 未被任何 btree 引用的页（孤儿页）：按旧页/原始字节扫描。

每条恢复记录标注来源与置信度（高/中/低）：
- 高：残留 cell 所在页能确定属于哪张表，且字段数与表结构吻合；
- 中：表归属靠字段数/类型推断（freelist 页等），推断唯一；
- 低：无法确定表归属，或多个候选表无法区分，仅按 col_1.. 导出。

能力边界（不夸大）：
- 只处理未加密库；加密库（SQLCipher/WCDB 等）不破解。
- ``secure_delete=ON`` 或 VACUUM 后残留通常已被清零，恢复不了。
- 残留 cell 被后续写入覆盖的部分无法还原；溢出页（overflow）
  链断裂的大字段记录会被跳过，靠文本扫描兜底。
- 恢复结果可能包含旧版本记录（rowid 现存但内容已更新），
  会在 note 中标注，请人工核对。
"""
from __future__ import annotations

import hashlib
import math
import sqlite3
import struct
from pathlib import Path

from .sqlite_recovery import list_tables, open_readonly, table_columns

SOURCE_UNALLOCATED = "未分配空间"
SOURCE_FREEBLOCK = "freeblock空闲块"
SOURCE_FREELIST = "freelist空闲页"
SOURCE_ORPHAN = "未引用页"
SOURCE_WAL = "WAL旧页"

_CONF_RANK = {"高": 3, "中": 2, "低": 1}
_MAX_PAYLOAD = 100_000_000


# ---------------------------------------------------------------- varint / record

def _read_varint(data: bytes, pos: int, end: int) -> tuple[int, int] | None:
    """SQLite varint：最多 9 字节，前 8 字节每字节 7 位，第 9 字节 8 位。"""
    result = 0
    for i in range(9):
        if pos >= end:
            return None
        b = data[pos]
        pos += 1
        if i == 8:
            result = (result << 8) | b
            return result, pos
        result = (result << 7) | (b & 0x7F)
        if not (b & 0x80):
            return result, pos
    return None  # pragma: no cover


def _serial_len(serial: int) -> int | None:
    if serial in (0, 8, 9):
        return 0
    if serial == 1:
        return 1
    if serial == 2:
        return 2
    if serial == 3:
        return 3
    if serial == 4:
        return 4
    if serial == 5:
        return 6
    if serial == 6 or serial == 7:
        return 8
    if serial in (10, 11):
        return None  # 保留值，出现即判定不是合法记录
    if serial >= 12:
        return (serial - 12) // 2 if serial % 2 == 0 else (serial - 13) // 2
    return None


def _parse_record(payload: bytes, encoding: str) -> list | None:
    """解析 record payload，严格校验：header 与各字段长度必须严丝合缝。"""
    hdr = _read_varint(payload, 0, len(payload))
    if hdr is None:
        return None
    header_len, pos = hdr
    if header_len < pos or header_len > len(payload):
        return None
    serials: list[int] = []
    while pos < header_len:
        r = _read_varint(payload, pos, header_len)
        if r is None:
            return None
        serial, pos = r
        if _serial_len(serial) is None:
            return None
        serials.append(serial)
    if pos != header_len or not serials:
        return None
    return _parse_values(serials, payload[header_len:], encoding)


def _parse_values(serials: list[int], raw_values: bytes,
                  encoding: str) -> list | None:
    values: list = []
    vpos = 0
    payload = raw_values
    for serial in serials:
        n = _serial_len(serial)
        assert n is not None
        if vpos + n > len(payload):
            return None
        raw = payload[vpos:vpos + n]
        vpos += n
        if serial == 0:
            values.append(None)
        elif serial in (1, 2, 3, 4, 5, 6):
            values.append(int.from_bytes(raw, "big", signed=True))
        elif serial == 7:
            val = struct.unpack(">d", raw)[0]
            if not math.isfinite(val):
                return None
            values.append(val)
        elif serial == 8:
            values.append(0)
        elif serial == 9:
            values.append(1)
        elif serial % 2 == 0:
            values.append(raw)
        else:
            try:
                values.append(raw.decode(encoding))
            except (UnicodeDecodeError, LookupError):
                return None
    if vpos != len(payload):
        return None
    return values


# ---------------------------------------------------------------- 数据库文件结构

class _DbFile:
    def __init__(self, db_path: str | Path):
        self.path = Path(db_path)
        self.data = self.path.read_bytes()
        if len(self.data) < 100 or self.data[:16] != b"SQLite format 3\x00":
            raise ValueError("不是未加密的 SQLite 数据库文件（文件头不符，可能为加密库）")
        page_size = int.from_bytes(self.data[16:18], "big")
        self.page_size = 65536 if page_size == 1 else page_size
        self.reserved = self.data[20]
        self.usable = self.page_size - self.reserved
        enc = int.from_bytes(self.data[56:60], "big")
        self.encoding = {1: "utf-8", 2: "utf-16-le", 3: "utf-16-be"}.get(enc, "utf-8")
        self.page_count = len(self.data) // self.page_size

    def page(self, page_no: int) -> bytes | None:
        if page_no < 1 or page_no > self.page_count:
            return None
        start = (page_no - 1) * self.page_size
        return self.data[start:start + self.page_size]

    def overflow_payload(self, first_page: int, remaining: int) -> bytes | None:
        out = bytearray()
        page_no = first_page
        seen: set[int] = set()
        while remaining > 0:
            if page_no in seen:
                return None
            seen.add(page_no)
            page = self.page(page_no)
            if page is None:
                return None
            take = min(remaining, self.usable - 4)
            out += page[4:4 + take]
            remaining -= take
            if remaining > 0:
                page_no = int.from_bytes(page[0:4], "big")
        return bytes(out)


def _btree_header(page: bytes, page_no: int, usable: int) -> dict | None:
    """解析 btree 页头；不像 btree 页则返回 None。"""
    base = 100 if page_no == 1 else 0
    if base + 8 > usable:
        return None
    ptype = page[base]
    if ptype not in (0x02, 0x05, 0x0A, 0x0D):
        return None
    freeblock = int.from_bytes(page[base + 1:base + 3], "big")
    ncells = int.from_bytes(page[base + 3:base + 5], "big")
    content_start = int.from_bytes(page[base + 5:base + 7], "big")
    if content_start == 0:
        content_start = 65536
    hdr_len = 12 if ptype in (0x02, 0x05) else 8
    ptr_array_end = base + hdr_len + 2 * ncells
    if content_start > usable or ptr_array_end > usable or ncells > usable // 2:
        return None
    if freeblock and not (0 < freeblock < usable):
        return None
    cell_ptrs = []
    for i in range(ncells):
        off = base + hdr_len + 2 * i
        ptr = int.from_bytes(page[off:off + 2], "big")
        if not (0 < ptr < usable):
            return None
        cell_ptrs.append(ptr)
    return {
        "type": ptype, "base": base, "hdr_len": hdr_len,
        "freeblock": freeblock, "ncells": ncells,
        "content_start": content_start, "cell_ptrs": cell_ptrs,
        "ptr_array_end": ptr_array_end,
        "rightmost": int.from_bytes(page[base + 8:base + 12], "big")
        if ptype in (0x02, 0x05) else None,
    }


def _freeblock_regions(page: bytes, first: int,
                       usable: int) -> list[tuple[int, int, int]]:
    """返回 [(块头offset, 块头+4, 块尾)]。块头 4 字节覆盖了原 cell 头部。"""
    regions = []
    seen: set[int] = set()
    off = first
    while off and off not in seen and 0 < off < usable - 3:
        seen.add(off)
        nxt = int.from_bytes(page[off:off + 2], "big")
        size = int.from_bytes(page[off + 2:off + 4], "big")
        if size < 4 or off + size > usable:
            break
        regions.append((off, off + 4, off + size))
        off = nxt
    return regions


def _parse_table_cell(db: _DbFile, page: bytes, offset: int,
                      usable: int) -> tuple[int, list, int] | None:
    """在 offset 处尝试解析 table leaf cell，返回 (rowid, values, cell总长)。"""
    if offset < 0 or offset >= usable:
        return None
    r = _read_varint(page, offset, usable)
    if r is None:
        return None
    payload_len, pos = r
    if payload_len < 2 or payload_len > _MAX_PAYLOAD:
        return None
    r = _read_varint(page, pos, usable)
    if r is None:
        return None
    rowid, pos = r
    if rowid >= 1 << 63:  # varint 按无符号读，rowid 为有符号 64 位
        rowid -= 1 << 64
    if rowid <= 0 or rowid >= 1 << 62:
        return None
    # 本地 payload 长度（溢出规则）
    x = usable - 35
    if payload_len <= x:
        local = payload_len
        overflow_page = None
    else:
        m = ((usable - 12) * 32 // 255) - 23
        k = m + (payload_len - m) % (usable - 4)
        local = k if k <= x else m
        if pos + local + 4 > usable:
            return None
        overflow_page = int.from_bytes(page[pos + local:pos + local + 4], "big")
    if pos + local > usable:
        return None
    payload = page[pos:pos + local]
    cell_len = (pos - offset) + local + (4 if overflow_page else 0)
    if overflow_page:
        rest = db.overflow_payload(overflow_page, payload_len - local)
        if rest is None:
            return None  # 溢出链断裂，跳过（文本扫描兜底）
        payload = payload + rest
    values = _parse_record(payload, db.encoding)
    if values is None:
        return None
    return rowid, values, cell_len


# ---------------------------------------------------------------- schema / 现存行

def _schema_info(conn: sqlite3.Connection) -> dict[str, dict]:
    info: dict[str, dict] = {}
    rows = conn.execute(
        "SELECT name, rootpage, sql FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    for name, rootpage, sql in rows:
        cols: list[str] = []
        types: list[str] = []
        pk_cols: list[tuple[int, str, str]] = []
        for cid, cname, ctype, _notnull, _dflt, pk in conn.execute(
                f'PRAGMA table_info("{name}")'):
            cols.append(cname)
            types.append((ctype or "").upper())
            if pk:
                pk_cols.append((pk, cname, (ctype or "").upper()))
        ipk_index = None
        if len(pk_cols) == 1 and pk_cols[0][2] == "INTEGER":
            ipk_index = cols.index(pk_cols[0][1])
        info[name] = {
            "rootpage": rootpage, "columns": cols, "types": types,
            "ipk_index": ipk_index,
            "without_rowid": bool(sql and "WITHOUT ROWID" in sql.upper()),
        }
    return info


def _values_hash(values: list) -> str:
    return hashlib.sha1(repr(tuple(values)).encode("utf-8", "surrogatepass")).hexdigest()


def _normalized(values: list, schema: dict | None, rowid: int) -> list:
    """INTEGER PRIMARY KEY 列在 record 中存 NULL，用 rowid 回填后比对。"""
    vals = list(values)
    if schema and schema["ipk_index"] is not None:
        i = schema["ipk_index"]
        if i < len(vals) and vals[i] is None:
            vals[i] = rowid
    return vals


def _live_index(conn: sqlite3.Connection, schema: dict[str, dict]):
    """现存行索引：(表,rowid)->hash、每表 hash 集合、忽略 IPK 列的 hash 集合。

    只存 hash 省内存。忽略 IPK 的版本用于比对 rowid 已丢失的
    freeblock 重构记录。
    """
    by_key: dict[tuple[str, int], str] = {}
    hashes: dict[str, set[str]] = {}
    hashes_noipk: dict[str, set[str]] = {}
    for name, sch in schema.items():
        hashes[name] = set()
        hashes_noipk[name] = set()
        if sch["without_rowid"]:
            continue
        try:
            cur = conn.execute(f'SELECT rowid, * FROM "{name}"')
        except sqlite3.Error:
            continue
        for row in cur:
            rowid, values = row[0], list(row[1:])
            h = _values_hash(values)
            by_key[(name, rowid)] = h
            hashes[name].add(h)
            if sch["ipk_index"] is not None:
                masked = list(values)
                masked[sch["ipk_index"]] = None
                hashes_noipk[name].add(_values_hash(masked))
            else:
                hashes_noipk[name].add(h)
    return by_key, hashes, hashes_noipk


def _page_owners(db: _DbFile, conn: sqlite3.Connection,
                 schema: dict[str, dict]) -> tuple[dict[int, str], set[int], set[int]]:
    """遍历各 btree，标记页归属：返回 (表页归属, 索引页, 溢出页)。"""
    owners: dict[int, str] = {1: "sqlite_master"}
    index_pages: set[int] = set()
    overflow_pages: set[int] = set()

    def mark_overflow(first: int, remaining: int) -> None:
        page_no, seen = first, set()
        while remaining > 0 and page_no not in seen:
            seen.add(page_no)
            page = db.page(page_no)
            if page is None:
                return
            overflow_pages.add(page_no)
            remaining -= min(remaining, db.usable - 4)
            if remaining > 0:
                page_no = int.from_bytes(page[0:4], "big")

    def walk_table(root: int, table: str) -> None:
        stack, seen = [root], set()
        while stack:
            page_no = stack.pop()
            if page_no in seen or page_no < 1:
                continue
            seen.add(page_no)
            page = db.page(page_no)
            if page is None:
                continue
            hdr = _btree_header(page, page_no, db.usable)
            if hdr is None:
                continue
            owners[page_no] = table
            if hdr["type"] == 0x05:
                for ptr in hdr["cell_ptrs"]:
                    stack.append(int.from_bytes(page[ptr:ptr + 4], "big"))
                if hdr["rightmost"]:
                    stack.append(hdr["rightmost"])
            elif hdr["type"] == 0x0D:
                for ptr in hdr["cell_ptrs"]:
                    # 仅为标记溢出页；解析失败不影响归属判断
                    r = _read_varint(page, ptr, db.usable)
                    if r is None:
                        continue
                    payload_len, pos = r
                    r2 = _read_varint(page, pos, db.usable)
                    if r2 is None:
                        continue
                    pos = r2[1]
                    x = db.usable - 35
                    if payload_len > x:
                        m = ((db.usable - 12) * 32 // 255) - 23
                        k = m + (payload_len - m) % (db.usable - 4)
                        local = k if k <= x else m
                        if pos + local + 4 <= db.usable:
                            ovf = int.from_bytes(
                                page[pos + local:pos + local + 4], "big")
                            mark_overflow(ovf, payload_len - local)

    def walk_index(root: int) -> None:
        stack, seen = [root], set()
        while stack:
            page_no = stack.pop()
            if page_no in seen or page_no < 1:
                continue
            seen.add(page_no)
            page = db.page(page_no)
            if page is None:
                continue
            hdr = _btree_header(page, page_no, db.usable)
            if hdr is None:
                continue
            index_pages.add(page_no)
            if hdr["type"] == 0x02:
                for ptr in hdr["cell_ptrs"]:
                    stack.append(int.from_bytes(page[ptr:ptr + 4], "big"))
                if hdr["rightmost"]:
                    stack.append(hdr["rightmost"])

    for name, sch in schema.items():
        if sch["rootpage"] and not sch["without_rowid"]:
            walk_table(sch["rootpage"], name)
    for (rootpage,) in conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE type='index' AND rootpage>0"):
        walk_index(rootpage)
    # WITHOUT ROWID 表的根是索引 btree
    for sch in schema.values():
        if sch["rootpage"] and sch["without_rowid"]:
            walk_index(sch["rootpage"])
    return owners, index_pages, overflow_pages


def _freelist_pages(db: _DbFile) -> tuple[set[int], dict[int, int]]:
    """返回 (freelist 全部页, trunk页->leaf指针个数)。"""
    trunk = int.from_bytes(db.data[32:36], "big")
    pages: set[int] = set()
    trunks: dict[int, int] = {}
    seen: set[int] = set()
    while trunk and trunk not in seen:
        seen.add(trunk)
        page = db.page(trunk)
        if page is None:
            break
        pages.add(trunk)
        nleaf = int.from_bytes(page[4:8], "big")
        max_leaf = (db.usable - 8) // 4
        if nleaf > max_leaf:
            nleaf = max_leaf
        trunks[trunk] = nleaf
        for i in range(nleaf):
            leaf = int.from_bytes(page[8 + 4 * i:12 + 4 * i], "big")
            if 1 <= leaf <= db.page_count:
                pages.add(leaf)
        trunk = int.from_bytes(page[0:4], "big")
    return pages, trunks


# ---------------------------------------------------------------- 候选记录判定

def _text_plausible(values: list) -> bool:
    for v in values:
        if isinstance(v, str) and v:
            if "\x00" in v:
                return False
            good = sum(1 for ch in v if ch.isprintable() or ch in "\n\r\t")
            if good / len(v) < 0.9:
                return False
    return True


def _type_score(values: list, sch: dict) -> int:
    """字段值与声明类型的吻合分，越高越像这张表的记录。"""
    score = 0
    for v, decl in zip(values, sch["types"]):
        if v is None:
            continue
        if "INT" in decl:
            score += 2 if isinstance(v, int) else -3
        elif any(t in decl for t in ("CHAR", "TEXT", "CLOB")):
            score += 2 if isinstance(v, str) else -3
        elif any(t in decl for t in ("REAL", "FLOA", "DOUB")):
            score += 2 if isinstance(v, (int, float)) else -3
        elif "BLOB" in decl:
            score += 1 if isinstance(v, bytes) else 0
        else:
            score += 1
    return score


class _Collector:
    def __init__(self, schema, live_by_key, live_hashes, live_hashes_noipk):
        self.schema = schema
        self.live_by_key = live_by_key
        self.live_hashes = live_hashes
        self.live_hashes_noipk = live_hashes_noipk
        self.records: dict[tuple, dict] = {}

    def add(self, rowid: int | None, values: list, source: str, page_no: int,
            offset: int, owner: str | None, structured: bool,
            reconstructed: bool = False) -> bool:
        """判定并收录一条候选记录；返回是否应跳过其字节范围继续扫描。"""
        if all(v is None for v in values) or not _text_plausible(values):
            return False
        # sqlite_master 的旧 schema 记录不是用户数据
        if (len(values) == 5 and values[0] in ("table", "index", "view", "trigger")
                and isinstance(values[4], str)
                and values[4].lstrip().upper().startswith("CREATE")):
            return True
        if (owner and owner in self.schema
                and len(self.schema[owner]["columns"]) != len(values)):
            return False
        candidates = [name for name, sch in self.schema.items()
                      if len(sch["columns"]) == len(values)
                      and not sch["without_rowid"]]
        table: str | None = None
        confidence = "低"
        note = ""
        if owner and owner in self.schema and len(self.schema[owner]["columns"]) == len(values):
            table = owner
            confidence = "中" if reconstructed else "高"
            if reconstructed:
                note = "freeblock重构，rowid已丢失"
        elif len(candidates) == 1:
            table, confidence = candidates[0], "中"
            note = "表归属按字段数推断"
        elif len(candidates) > 1:
            scored = sorted(candidates,
                            key=lambda n: _type_score(values, self.schema[n]),
                            reverse=True)
            best = _type_score(values, self.schema[scored[0]])
            second = _type_score(values, self.schema[scored[1]])
            if best > second and best >= 0:
                table, confidence = scored[0], "中"
                note = "表归属按字段数与类型推断"
            else:
                note = "候选表：" + "/".join(candidates)
        elif not structured and sum(
                len(v) for v in values if isinstance(v, str)) < 4:
            return False  # 无结构依据又无足够文本内容，多半是误报

        sch = self.schema.get(table) if table else None
        norm = _normalized(values, sch, rowid) if rowid is not None else list(values)
        h = _values_hash(norm)
        if rowid is not None:
            # 与现存行完全相同 -> 不是已删除记录
            if table and self.live_by_key.get((table, rowid)) == h:
                return True
            if table is None and any(
                    self.live_by_key.get((c, rowid)) == h for c in candidates):
                return True
            if table and (table, rowid) in self.live_by_key:
                note = (note + "；" if note else "") + "rowid现存但内容不同（旧版本）"
        elif table and h in self.live_hashes_noipk.get(table, set()):
            # freeblock 空间本身即已删除证据，保留但标注
            note = (note + "；" if note else "") + "与某现存行内容相同（旧版本或同内容已删除行）"

        fields = None
        if table:
            fields = dict(zip(self.schema[table]["columns"], norm))
        key = (table or "", rowid if rowid is not None else -1, h)
        existing = self.records.get(key)
        if existing is None:
            self.records[key] = {
                "table": table, "rowid": rowid, "values": norm,
                "fields": fields, "source": source, "sources": [source],
                "confidence": confidence, "page": page_no, "offset": offset,
                "note": note, "candidates": candidates,
            }
        else:
            if source not in existing["sources"]:
                existing["sources"].append(source)
            if _CONF_RANK[confidence] > _CONF_RANK[existing["confidence"]]:
                existing.update(confidence=confidence, source=source,
                                page=page_no, offset=offset,
                                note=note or existing["note"])
        return True



# ---------------------------------------------------------------- freeblock 重构

def _varint_len(v: int) -> int:
    n = 1
    while v >= 0x80 and n < 9:
        v >>= 7
        n += 1
    return n


def _split_unknown_values(raw: bytes, sch: dict, count: int,
                          encoding: str) -> list[list]:
    """把记录头被覆盖的前 count 个字段值从 raw 中切分出来。

    按声明类型枚举可能的 serial 长度；返回所有可行切分（至多 5 个），
    调用方要求唯一解才采纳，避免猜测。
    """
    solutions: list[list] = []

    def rec(idx: int, pos: int, acc: list) -> None:
        if len(solutions) > 4:
            return
        if idx == count:
            if pos == len(raw):
                solutions.append(list(acc))
            return
        decl = sch["types"][idx]
        remaining = len(raw) - pos
        last = idx == count - 1
        options: list[tuple[int, object]] = []
        if sch["ipk_index"] == idx:
            options = [(0, None)]  # IPK 列在 record 中恒为 NULL
        elif "INT" in decl:
            options = [(0, None)] + [
                (n, int.from_bytes(raw[pos:pos + n], "big", signed=True))
                for n in (1, 2, 3, 4, 6, 8) if n <= remaining]
        elif any(t in decl for t in ("CHAR", "TEXT", "CLOB")):
            lengths = [remaining] if last else range(0, remaining + 1)
            for n in lengths:
                try:
                    text = raw[pos:pos + n].decode(encoding)
                except (UnicodeDecodeError, LookupError):
                    continue
                if _text_plausible([text]):
                    options.append((n, text if n else None))
        elif any(t in decl for t in ("REAL", "FLOA", "DOUB")):
            options = [(0, None)]
            if remaining >= 8:
                val = struct.unpack(">d", raw[pos:pos + 8])[0]
                if math.isfinite(val):
                    options.append((8, val))
            options += [
                (n, int.from_bytes(raw[pos:pos + n], "big", signed=True))
                for n in (1, 2, 3, 4, 6, 8) if n <= remaining]
        else:  # BLOB 或无声明类型
            lengths = [remaining] if last else range(0, remaining + 1)
            options = [(n, raw[pos:pos + n] if n else None) for n in lengths]
        for n, val in options:
            if last and pos + n != len(raw):
                continue
            if not last and pos + n > len(raw):
                continue
            acc.append(val)
            rec(idx + 1, pos + n, acc)
            acc.pop()

    rec(0, 0, [])
    # 去重（同一 values 可能由不同长度解释得到，如 NULL 与空串）
    uniq: list[list] = []
    for sol in solutions:
        if sol not in uniq:
            uniq.append(sol)
    return uniq


def _reconstruct_at(db: _DbFile, page: bytes, offset: int,
                    boundaries: list[int], sch: dict) -> list | None:
    """在被删 cell 起始处（前 4 字节已覆盖）按表结构重构记录。

    枚举 cell 前缀长度与记录头长度，用残存的 serial 类型尾部、
    字段值总长度与声明类型做严丝合缝校验；仅唯一最优解才返回。
    rowid 已被覆盖，无法恢复（返回的 values 中 IPK 列为 None）。
    """
    k = len(sch["columns"])
    usable = db.usable
    solutions: dict[tuple, int] = {}  # values tuple -> type score

    def consider(values: list) -> None:
        if all(v is None for v in values) or not _text_plausible(values):
            return
        score = _type_score(values, sch)
        if score < 0:
            return
        key = tuple(values)
        if key not in solutions or score > solutions[key]:
            solutions[key] = score

    for prefix_len in range(2, 11):
        record_start = offset + prefix_len
        destroyed = max(0, 4 - prefix_len)  # 记录头被覆盖的字节数
        if destroyed == 0:
            # 记录头完整残存（前缀较长时），只需校验 cell 尾界
            if record_start >= usable:
                continue
            tail = page[offset + 4:record_start]
            if tail and (tail[-1] & 0x80 or
                         any(not (b & 0x80) for b in tail[:-1])):
                continue  # 残存前缀尾部不符合 varint 形态
            hdr = _read_varint(page, record_start, usable)
            if hdr is None:
                continue
            header_len, pos = hdr
            serials: list[int] = []
            ok = True
            for _ in range(k):
                r = _read_varint(page, pos, record_start + header_len)
                if r is None or _serial_len(r[0]) is None:
                    ok = False
                    break
                serials.append(r[0])
                pos = r[1]
            if not ok or pos != record_start + header_len:
                continue
            values_start = record_start + header_len
            for end in boundaries:
                payload_len = end - record_start
                if payload_len <= 0 or payload_len > usable - 35:
                    continue  # 溢出记录不重构
                if not (1 <= _varint_len(payload_len) < prefix_len):
                    continue
                values = _parse_values(serials, page[values_start:end],
                                       db.encoding)
                if values is not None:
                    consider(values)
            continue
        # 记录头前部被覆盖：枚举 header_len，残存尾部应为后段 serial 类型
        for header_len in range(1, 2 + 9 * k):
            if header_len <= destroyed:
                continue
            tail_len = header_len - destroyed
            tail_start = offset + 4
            if tail_start + tail_len > usable:
                continue
            serials_tail: list[int] = []
            pos = tail_start
            ok = True
            while pos < tail_start + tail_len:
                r = _read_varint(page, pos, tail_start + tail_len)
                if r is None or _serial_len(r[0]) is None:
                    ok = False
                    break
                serials_tail.append(r[0])
                pos = r[1]
            if not ok or pos != tail_start + tail_len:
                continue
            unknown_count = k - len(serials_tail)
            if unknown_count < 0:
                continue
            # 被覆盖部分 = header_len varint + 前 unknown_count 个 serial varint
            rem = destroyed - _varint_len(header_len)
            if unknown_count == 0 and rem != 0:
                continue
            if unknown_count > 0 and not (unknown_count <= rem <= 9 * unknown_count):
                continue
            values_start = offset + prefix_len + header_len
            known_len = sum(_serial_len(s) or 0 for s in serials_tail)
            for end in boundaries:
                payload_len = end - record_start
                if payload_len <= 0 or payload_len > usable - 35:
                    continue
                if not (1 <= _varint_len(payload_len) < prefix_len):
                    continue
                unknown_len = (end - values_start) - known_len
                if unknown_len < 0:
                    continue
                known_values = _parse_values(
                    serials_tail,
                    page[values_start + unknown_len:end], db.encoding)
                if known_values is None:
                    continue
                for first in _split_unknown_values(
                        page[values_start:values_start + unknown_len],
                        sch, unknown_count, db.encoding):
                    consider(first + known_values)
    if not solutions:
        return None
    best_score = max(solutions.values())
    best = [list(v) for v, sc in solutions.items() if sc == best_score]
    return best[0] if len(best) == 1 else None


def _scan_freeblock_reconstruct(db: _DbFile, collector: _Collector,
                                page: bytes, page_no: int, head: int,
                                region_end: int, source: str,
                                owner: str | None) -> None:
    """对 freeblock 块头及块内旧块头位置做记录重构（需已知表结构）。"""
    if not owner or owner not in collector.schema:
        return
    sch = collector.schema[owner]
    # 块内旧 freeblock 头位置 = 相邻被删 cell 的起始处，也是 cell 尾界候选
    inner: list[int] = []
    for q in range(head + 4, region_end - 3):
        nxt = int.from_bytes(page[q:q + 2], "big")
        size = int.from_bytes(page[q + 2:q + 4], "big")
        if size >= 8 and q + size <= db.usable and (nxt == 0 or nxt < db.usable):
            inner.append(q)
    boundaries = sorted(set(inner + [region_end]))
    for offset in [head] + inner:
        ends = [b for b in boundaries if b > offset]
        if not ends:
            continue
        values = _reconstruct_at(db, page, offset, ends, sch)
        if values is not None:
            collector.add(None, values, source, page_no, offset, owner,
                          structured=True, reconstructed=True)

# ---------------------------------------------------------------- 主扫描

def _scan_region(db: _DbFile, collector: _Collector, page: bytes, page_no: int,
                 start: int, end: int, source: str, owner: str | None,
                 require_schema: bool = False) -> None:
    offset = start
    end = min(end, db.usable)
    while offset < end:
        parsed = _parse_table_cell(db, page, offset, db.usable)
        if parsed is None:
            offset += 1
            continue
        rowid, values, cell_len = parsed
        if require_schema and not any(
                len(sch["columns"]) == len(values)
                for sch in collector.schema.values()):
            offset += 1
            continue
        if collector.add(rowid, values, source, page_no, offset, owner,
                         structured=False):
            offset += max(cell_len, 1)
        else:
            offset += 1


def _scan_btree_page_residue(db: _DbFile, collector: _Collector, page: bytes,
                             page_no: int, hdr: dict, owner: str | None,
                             source_prefix: str | None = None) -> None:
    """扫描 btree 页的未分配空间与 freeblock 区域。"""
    unalloc_source = source_prefix or SOURCE_UNALLOCATED
    fb_source = source_prefix or SOURCE_FREEBLOCK
    if hdr["ptr_array_end"] < hdr["content_start"]:
        _scan_region(db, collector, page, page_no, hdr["ptr_array_end"],
                     hdr["content_start"], unalloc_source, owner)
    for head, start, end in _freeblock_regions(page, hdr["freeblock"], db.usable):
        _scan_region(db, collector, page, page_no, start, end, fb_source, owner)
        _scan_freeblock_reconstruct(db, collector, page, page_no, head, end,
                                    fb_source, owner)


def _scan_wal(db: _DbFile, collector: _Collector,
              owners: dict[int, str]) -> None:
    wal_path = Path(str(db.path) + "-wal")
    if not wal_path.exists():
        return
    wal = wal_path.read_bytes()
    if len(wal) < 32:
        return
    magic = int.from_bytes(wal[0:4], "big")
    if magic not in (0x377F0682, 0x377F0683):
        return
    wal_page_size = int.from_bytes(wal[8:12], "big")
    if wal_page_size != db.page_size:
        return
    salt = wal[16:20]  # 仅 salt-1 恒定，salt-2 随事务递增
    frame_size = 24 + wal_page_size
    pos = 32
    while pos + frame_size <= len(wal):
        frame = wal[pos:pos + frame_size]
        pos += frame_size
        if frame[8:12] != salt:
            continue  # checkpoint 重置前的过期帧
        page_no = int.from_bytes(frame[0:4], "big")
        page = frame[24:]
        hdr = _btree_header(page, page_no, db.usable)
        if hdr is None:
            continue
        owner = owners.get(page_no)
        if hdr["type"] == 0x0D:
            for ptr in hdr["cell_ptrs"]:
                parsed = _parse_table_cell(db, page, ptr, db.usable)
                if parsed:
                    rowid, values, _ = parsed
                    collector.add(rowid, values, SOURCE_WAL, page_no, ptr,
                                  owner, structured=True)
        _scan_btree_page_residue(db, collector, page, page_no, hdr, owner,
                                 source_prefix=SOURCE_WAL)


def recover_deleted_records(db_path: str | Path) -> list[dict]:
    """恢复未加密 SQLite 库中已删除的完整记录。

    返回 list[dict]，每条含 table（可能为 None）、rowid、values、fields
    （表归属确定时为字段名->值）、source/sources、confidence（高/中/低）、
    page、offset、note、candidates。现存行不会出现在结果中。
    """
    db = _DbFile(db_path)
    conn = open_readonly(db_path)
    try:
        schema = _schema_info(conn)
        live_by_key, live_hashes, live_hashes_noipk = _live_index(conn, schema)
        owners, index_pages, overflow_pages = _page_owners(db, conn, schema)
    finally:
        conn.close()
    collector = _Collector(schema, live_by_key, live_hashes, live_hashes_noipk)
    freelist, trunks = _freelist_pages(db)

    for page_no in range(1, db.page_count + 1):
        page = db.page(page_no)
        if page is None:
            continue
        if page_no in trunks:
            # trunk 页头部被 freelist 链覆盖，扫描其余区域
            start = 8 + 4 * trunks[page_no]
            _scan_region(db, collector, page, page_no, start, db.usable,
                         SOURCE_FREELIST, None)
            continue
        if page_no in freelist:
            hdr = _btree_header(page, page_no, db.usable)
            if hdr is not None and hdr["type"] == 0x0D:
                for ptr in hdr["cell_ptrs"]:
                    parsed = _parse_table_cell(db, page, ptr, db.usable)
                    if parsed:
                        rowid, values, _ = parsed
                        collector.add(rowid, values, SOURCE_FREELIST,
                                      page_no, ptr, None, structured=True)
                _scan_btree_page_residue(db, collector, page, page_no, hdr,
                                         None, source_prefix=SOURCE_FREELIST)
            else:
                _scan_region(db, collector, page, page_no, 0, db.usable,
                             SOURCE_FREELIST, None)
            continue
        if page_no in owners or page_no in index_pages:
            hdr = _btree_header(page, page_no, db.usable)
            if hdr is not None:
                _scan_btree_page_residue(db, collector, page, page_no, hdr,
                                         owners.get(page_no))
            continue
        if page_no in overflow_pages:
            continue
        # 未被引用的页：可能是旧 btree 页或旧溢出页，要求字段数吻合
        hdr = _btree_header(page, page_no, db.usable)
        if hdr is not None and hdr["type"] == 0x0D:
            for ptr in hdr["cell_ptrs"]:
                parsed = _parse_table_cell(db, page, ptr, db.usable)
                if parsed:
                    rowid, values, _ = parsed
                    collector.add(rowid, values, SOURCE_ORPHAN, page_no, ptr,
                                  None, structured=True)
            _scan_btree_page_residue(db, collector, page, page_no, hdr,
                                     None, source_prefix=SOURCE_ORPHAN)
        else:
            _scan_region(db, collector, page, page_no, 0, db.usable,
                         SOURCE_ORPHAN, None)

    _scan_wal(db, collector, owners)

    records = sorted(
        collector.records.values(),
        key=lambda r: (r["table"] or "~", r["rowid"] if r["rowid"] is not None else -1,
                       r["page"], r["offset"]),
    )
    return records
