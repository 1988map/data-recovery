"""通讯录 / 通话记录解析导出。

识别常见表结构（Android contacts2.db / calllog 的简化字段名及
中英文别名），导出 vCard（通讯录）/ CSV（通话记录）。
表结构不匹配时回退为通用导出：所有表逐张导出 CSV，不丢数据。
"""
from __future__ import annotations

import csv
from pathlib import Path

from .sqlite_recovery import dump_table, list_tables, open_readonly, table_columns, _cell

_NAME_COLS = ("display_name", "name", "contact_name", "姓名", "nickname", "remark")
_PHONE_COLS = ("number", "phone", "phone_number", "mobile", "tel", "电话", "手机号")
_EMAIL_COLS = ("email", "mail", "邮箱")
_DATE_COLS = ("date", "call_date", "timestamp", "time", "通话时间")
_DURATION_COLS = ("duration", "call_duration", "时长")
_TYPE_COLS = ("type", "call_type", "类型")


def _pick(cols: list[str], candidates: tuple[str, ...]) -> str | None:
    lower = {c.lower(): c for c in cols}
    for cand in candidates:
        if cand.lower() in lower:
            return lower[cand.lower()]
    return None


def _find_table(conn, required_groups: list[tuple[str, ...]]) -> tuple[str, dict] | None:
    """找第一张同时具备每组至少一个候选列的表。"""
    for table in list_tables(conn):
        cols = table_columns(conn, table)
        picked = {}
        ok = True
        for group in required_groups:
            col = _pick(cols, group)
            if col is None:
                ok = False
                break
            picked[group[0]] = col
        if ok:
            return table, picked
    return None


def _generic_export(conn, out: Path) -> list[str]:
    files = []
    for table in list_tables(conn):
        cols, rows = dump_table(conn, table)
        p = out / f"{table}.csv"
        with p.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for row in rows:
                w.writerow({c: _cell(row.get(c)) for c in cols})
        files.append(str(p))
    return files


def export_contacts(db_path: str | Path, out_dir: str | Path) -> dict:
    """导出通讯录为 vCard；找不到匹配表结构时通用导出 CSV。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    conn = open_readonly(db_path)
    try:
        hit = _find_table(conn, [_NAME_COLS, _PHONE_COLS])
        if hit is None:
            files = _generic_export(conn, out)
            return {"mode": "generic", "contacts": 0, "files": files}
        table, picked = hit
        cols = table_columns(conn, table)
        email_col = _pick(cols, _EMAIL_COLS)
        _, rows = dump_table(conn, table)
        cards = []
        for row in rows:
            name = _cell(row.get(picked["display_name"])).strip()
            phone = _cell(row.get(picked["number"])).strip()
            if not name and not phone:
                continue
            lines = ["BEGIN:VCARD", "VERSION:3.0", f"FN:{name or phone}"]
            if phone:
                lines.append(f"TEL;TYPE=CELL:{phone}")
            if email_col and row.get(email_col):
                lines.append(f"EMAIL:{_cell(row[email_col])}")
            lines.append("END:VCARD")
            cards.append("\n".join(lines))
        vcf = out / "contacts.vcf"
        vcf.write_text("\n".join(cards) + ("\n" if cards else ""), encoding="utf-8")
        return {"mode": "vcard", "table": table, "contacts": len(cards), "files": [str(vcf)]}
    finally:
        conn.close()


def export_calllog(db_path: str | Path, out_dir: str | Path) -> dict:
    """导出通话记录为 CSV（号码/时间/时长/类型）；不匹配时通用导出。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    conn = open_readonly(db_path)
    try:
        hit = _find_table(conn, [_PHONE_COLS, _DATE_COLS])
        if hit is None:
            files = _generic_export(conn, out)
            return {"mode": "generic", "records": 0, "files": files}
        table, picked = hit
        cols = table_columns(conn, table)
        name_col = _pick(cols, _NAME_COLS)
        dur_col = _pick(cols, _DURATION_COLS)
        type_col = _pick(cols, _TYPE_COLS)
        _, rows = dump_table(conn, table)
        p = out / "calllog.csv"
        with p.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["name", "number", "date", "duration", "type"])
            for row in rows:
                w.writerow([
                    _cell(row.get(name_col)) if name_col else "",
                    _cell(row.get(picked["number"])),
                    _cell(row.get(picked["date"])),
                    _cell(row.get(dur_col)) if dur_col else "",
                    _cell(row.get(type_col)) if type_col else "",
                ])
        return {"mode": "calllog", "table": table, "records": len(rows), "files": [str(p)]}
    finally:
        conn.close()
