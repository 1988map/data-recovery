"""SQLite 数据库解析、记录级已删除恢复与已删除文本扫描。

能力边界（不夸大）：
- 能打开未加密的 SQLite 数据库，自动发现表并导出全部现存行。
- 已删除记录恢复（record_recovery 模块）：解析未分配空间、
  freeblock、freelist 空闲页与 WAL 旧页中残留的完整记录 cell，
  导出带字段的记录并标注来源与置信度；freeblock 中记录头被
  覆盖的靠表结构重构，rowid 通常丢失。
- 记录级恢复不到的残留再用「原始字节字符串扫描」兜底：提取
  库文件中残留的可打印文本，扣除现存行文本后标注为
  「疑似已删除文本」，无字段对应与时间顺序。
- secure_delete=ON 或 VACUUM 之后残留通常已被清零，扫不到。
- 加密数据库（如微信 EnMicroMsg.db 的 SQLCipher 加密）无法直接打开，
  需要用户先用合法方式解密，本工具不做破解。
"""
from __future__ import annotations

import csv
import html
import re
import sqlite3
from pathlib import Path

# 可打印文本片段：连续的 ASCII 可见字符或常见 CJK 字符
_TEXT_RE = re.compile(r"[\x20-\x7e\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]{4,}")
_UTF16_RE = re.compile(rb"(?:[\x20-\x7e]\x00){4,}")


def open_readonly(db_path: str | Path) -> sqlite3.Connection:
    """以只读模式打开数据库，避免修改源文件。"""
    uri = f"file:{Path(db_path).resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def list_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [r[0] for r in rows]


def table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]


def dump_table(conn: sqlite3.Connection, table: str) -> tuple[list[str], list[dict]]:
    cols = table_columns(conn, table)
    rows = [dict(r) for r in conn.execute(f'SELECT * FROM "{table}"')]
    return cols, rows


def _live_text_values(conn: sqlite3.Connection) -> set[str]:
    """收集所有现存行中的文本值，用于从残留扫描中扣除。"""
    live: set[str] = set()
    for table in list_tables(conn):
        _, rows = dump_table(conn, table)
        for row in rows:
            for v in row.values():
                if isinstance(v, str) and v:
                    live.add(v)
    return live


def scan_deleted_text(db_path: str | Path, min_len: int = 4) -> list[str]:
    """扫描库文件原始字节，返回疑似已删除的残留文本片段（去重、保序）。

    扣除：表名/列名等结构文本、以及仍存在于现存行中的文本。
    """
    data = Path(db_path).read_bytes()
    conn = open_readonly(db_path)
    try:
        live = _live_text_values(conn)
        structural = set(list_tables(conn))
        for t in list_tables(conn):
            structural.update(table_columns(conn, t))
    finally:
        conn.close()

    found: list[str] = []
    seen: set[str] = set()

    def consider(text: str) -> None:
        # 片段可能把现存文本与残留文本粘连在一起，先剔除现存子串再切分
        for lv in live:
            if lv and lv in text:
                text = text.replace(lv, "\n")
        for part in text.split("\n"):
            part = part.strip()
            if len(part) < min_len or part in seen:
                continue
            if part in live or part in structural:
                continue
            # 库文件结构噪音：文件头与建表语句不是用户数据
            if part.startswith(("SQLite format", "CREATE TABLE", "CREATE INDEX")):
                continue
            if "CREATE TABLE" in part or "PRIMARY KEY" in part:
                continue
            if any(part in lv for lv in live):
                continue
            seen.add(part)
            found.append(part)

    # UTF-8 / ASCII / CJK 片段
    decoded = data.decode("utf-8", errors="ignore")
    for m in _TEXT_RE.finditer(decoded):
        consider(m.group(0))
    # UTF-16LE 片段
    for m in _UTF16_RE.finditer(data):
        consider(m.group(0).decode("utf-16-le", errors="ignore"))
    return found


def export_chat(db_path: str | Path, out_dir: str | Path) -> dict:
    """通用表扫描导出：每张表一个 CSV + 汇总 HTML + 已删除记录恢复
    + 疑似已删除文本清单（兜底）。

    返回报告 dict：表名->行数、恢复记录条数、疑似已删除文本条数、
    输出文件列表。
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    conn = open_readonly(db_path)
    report: dict = {"tables": {}, "files": []}
    html_parts = ["<html><head><meta charset='utf-8'><title>聊天恢复导出</title></head><body>"]
    try:
        for table in list_tables(conn):
            cols, rows = dump_table(conn, table)
            report["tables"][table] = len(rows)
            csv_path = out / f"{table}.csv"
            with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, fieldnames=cols)
                w.writeheader()
                for row in rows:
                    w.writerow({c: _cell(row.get(c)) for c in cols})
            report["files"].append(str(csv_path))
            html_parts.append(f"<h2>{html.escape(table)}（{len(rows)} 行）</h2><table border='1'>")
            html_parts.append("<tr>" + "".join(f"<th>{html.escape(c)}</th>" for c in cols) + "</tr>")
            for row in rows:
                html_parts.append(
                    "<tr>" + "".join(f"<td>{html.escape(_cell(row.get(c)))}</td>" for c in cols) + "</tr>"
                )
            html_parts.append("</table>")
    finally:
        conn.close()

    # 记录级已删除恢复（延迟导入，避免与 record_recovery 循环依赖）
    from .record_recovery import recover_deleted_records

    recovered = recover_deleted_records(db_path)
    report["recovered_records"] = len(recovered)
    by_source: dict[str, int] = {}
    for rec in recovered:
        by_source[rec["source"]] = by_source.get(rec["source"], 0) + 1
    report["recovered_by_source"] = by_source
    meta_cols = ["_rowid", "_source", "_confidence", "_page", "_offset", "_note"]
    grouped: dict[str, list[dict]] = {}
    for rec in recovered:
        grouped.setdefault(rec["table"] or "unknown", []).append(rec)
    for table, recs in sorted(grouped.items()):
        if table == "unknown":
            width = max(len(r["values"]) for r in recs)
            field_cols = [f"col_{i + 1}" for i in range(width)]
        else:
            field_cols = list(recs[0]["fields"].keys()) if recs[0]["fields"] else []
        csv_path = out / f"recovered_records_{table}.csv"
        with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=meta_cols + field_cols)
            w.writeheader()
            for rec in recs:
                row = {
                    "_rowid": "" if rec["rowid"] is None else rec["rowid"],
                    "_source": "/".join(rec["sources"]),
                    "_confidence": rec["confidence"],
                    "_page": rec["page"], "_offset": rec["offset"],
                    "_note": rec["note"],
                }
                if rec["fields"]:
                    row.update({c: _cell(rec["fields"].get(c)) for c in field_cols})
                else:
                    row.update({f"col_{i + 1}": _cell(v)
                                for i, v in enumerate(rec["values"])})
                w.writerow(row)
        report["files"].append(str(csv_path))
    html_parts.append(f"<h2>已删除记录恢复（{len(recovered)} 条）</h2>")
    if recovered:
        html_parts.append("<table border='1'><tr><th>表</th><th>rowid</th>"
                          "<th>来源</th><th>置信度</th><th>字段</th><th>备注</th></tr>")
        for rec in recovered:
            fields_text = "; ".join(
                f"{k}={_cell(v)}" for k, v in (rec["fields"] or {}).items()
            ) or "; ".join(_cell(v) for v in rec["values"])
            html_parts.append(
                "<tr>" + "".join(
                    f"<td>{html.escape(str(x))}</td>"
                    for x in (rec["table"] or "未知表",
                              "" if rec["rowid"] is None else rec["rowid"],
                              "/".join(rec["sources"]), rec["confidence"],
                              fields_text, rec["note"])
                ) + "</tr>"
            )
        html_parts.append("</table>")

    deleted = scan_deleted_text(db_path)
    report["suspected_deleted_texts"] = len(deleted)
    del_path = out / "suspected_deleted_texts.txt"
    del_path.write_text("\n".join(deleted), encoding="utf-8")
    report["files"].append(str(del_path))
    html_parts.append(f"<h2>疑似已删除文本（{len(deleted)} 条）</h2><ul>")
    html_parts += [f"<li>{html.escape(t)}</li>" for t in deleted]
    html_parts.append("</ul></body></html>")
    html_path = out / "index.html"
    html_path.write_text("\n".join(html_parts), encoding="utf-8")
    report["files"].append(str(html_path))
    return report


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bytes):
        return f"<blob {len(v)} bytes>"
    return str(v)
