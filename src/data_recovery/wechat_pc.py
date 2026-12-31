"""电脑微信明文库专用解析（解密后的 contact / message 库）。

适配结构（均为公开已知的常见表结构，字段名大小写不敏感）：
- 联系人库 contact.db：``contact`` 表（username / alias / nick_name /
  remark / delete_flag 等），兼容旧版 MicroMsg.db 的 ``Contact`` 表
  （UserName / Alias / NickName / Remark）。
- 消息库 message_*.db：每会话一张 ``Msg_<md5(username)>`` 表
  （local_id / server_id / real_sender_id / create_time / local_type /
  message_content / compress_content 等）+ ``Name2Id`` 映射表
  （rowid -> user_name）；兼容旧版 ``MSG`` 表（talker / content /
  createTime 等）。

导出联系人/聊天记录 CSV，现存行与记录级恢复出的已删除行合并输出，
用 _status 列区分（现存 / 已删除恢复），恢复行另标注来源与置信度。
结构不匹配时回退通用导出（export_chat），不丢数据。

能力边界（不夸大）：
- 只处理已合法解密的明文库；WCDB/SQLCipher 加密库不破解。
- message_content 为 zstd 压缩时（compress_content），仅当运行环境
  自带 zstd 解压能力（Python 3.14+ 标准库 compression.zstd，或已装
  zstandard 包）才解压，否则标注占位，不引入第三方依赖。
- Msg_ 表名是 username 的 md5，只能靠 Name2Id/联系人表中的已知
  username 反查会话对象，查不到时保留 md5 原样。
"""
from __future__ import annotations

import csv
import hashlib
from datetime import datetime
from pathlib import Path

from .record_recovery import recover_deleted_records
from .sqlite_recovery import _cell, export_chat, list_tables, open_readonly, table_columns

_CONTACT_ALIASES = {
    "username": ("username", "user_name", "wxid"),
    "alias": ("alias",),
    "nick_name": ("nick_name", "nickname"),
    "remark": ("remark",),
    "delete_flag": ("delete_flag", "deleteflag"),
    "local_type": ("local_type", "type"),
    "big_head_url": ("big_head_url", "bigheadimgurl"),
    "small_head_url": ("small_head_url", "smallheadimgurl"),
    "description": ("description", "desc"),
}
_MESSAGE_ALIASES = {
    "local_id": ("local_id", "localid", "msgid"),
    "server_id": ("server_id", "msgsvrid"),
    "real_sender_id": ("real_sender_id", "sender_id"),
    "create_time": ("create_time", "createtime"),
    "local_type": ("local_type", "type"),
    "message_content": ("message_content", "content", "strcontent"),
    "compress_content": ("compress_content",),
    "talker": ("talker",),
    "is_sender": ("is_sender", "issender"),
}
_CONTACT_OUT = ["username", "alias", "nick_name", "remark", "delete_flag",
                "local_type", "big_head_url", "small_head_url", "description",
                "_status", "_source", "_confidence", "_note"]
_MESSAGE_OUT = ["conversation", "local_id", "server_id", "sender",
                "create_time", "create_time_iso", "local_type", "content",
                "_status", "_source", "_confidence", "_note"]


def _alias_map(cols: list[str], aliases: dict[str, tuple[str, ...]]) -> dict[str, str]:
    lower = {c.lower(): c for c in cols}
    out: dict[str, str] = {}
    for canonical, names in aliases.items():
        for name in names:
            if name in lower:
                out[canonical] = lower[name]
                break
    return out


def _find_contact_table(conn) -> tuple[str, dict[str, str]] | None:
    best = None
    for table in list_tables(conn):
        amap = _alias_map(table_columns(conn, table), _CONTACT_ALIASES)
        if "username" in amap and ("nick_name" in amap or "remark" in amap):
            if table.lower() == "contact":
                return table, amap
            best = best or (table, amap)
    return best


def _find_message_tables(conn) -> list[tuple[str, dict[str, str]]]:
    found = []
    for table in list_tables(conn):
        amap = _alias_map(table_columns(conn, table), _MESSAGE_ALIASES)
        if "message_content" not in amap or "create_time" not in amap:
            continue
        if table.startswith("Msg_") or table.lower() in ("msg", "message"):
            found.append((table, amap))
    return found


def _name2id_map(conn) -> dict[int, str]:
    for table in list_tables(conn):
        if table.lower() == "name2id":
            cols = table_columns(conn, table)
            amap = _alias_map(cols, {"user_name": ("user_name", "username")})
            if "user_name" not in amap:
                return {}
            return {row[0]: row[1] for row in conn.execute(
                f'SELECT rowid, "{amap["user_name"]}" FROM "{table}"')}
    return {}


def _try_zstd_decompress(data: bytes) -> str | None:
    try:
        from compression import zstd  # Python 3.14+ 标准库
        return zstd.decompress(data).decode("utf-8", errors="replace")
    except Exception:
        pass
    try:
        import zstandard  # 用户环境已装时才用，不作为依赖
        return zstandard.ZstdDecompressor().decompress(
            data, max_output_size=100_000_000).decode("utf-8", errors="replace")
    except Exception:
        return None


def _content_text(row: dict, amap: dict[str, str]) -> str:
    content = row.get(amap["message_content"]) if "message_content" in amap else None
    if isinstance(content, str) and content:
        return content
    if isinstance(content, bytes) and content:
        if content[:4] == b"\x28\xb5\x2f\xfd":  # zstd magic
            text = _try_zstd_decompress(content)
            return text if text is not None else f"<zstd压缩内容，未解压 {len(content)} bytes>"
        return content.decode("utf-8", errors="replace")
    compress = row.get(amap["compress_content"]) if "compress_content" in amap else None
    if isinstance(compress, bytes) and compress:
        text = _try_zstd_decompress(compress)
        return text if text is not None else f"<zstd压缩内容，未解压 {len(compress)} bytes>"
    return _cell(content)


def _time_iso(value) -> str:
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return ""
    if ts > 1e12:  # 毫秒
        ts /= 1000
    if ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return ""


def _recovered_for(recovered: list[dict], table: str) -> list[dict]:
    """属于某表的恢复记录（含归属未定但候选包含该表的低置信记录）。"""
    return [r for r in recovered
            if r["table"] == table
            or (r["table"] is None and table in r["candidates"])]


def _fields_case_insensitive(rec: dict, cols: list[str]) -> dict:
    """把恢复记录的 fields/values 按列名（大小写不敏感）整理成 dict。"""
    if rec["fields"]:
        lower = {k.lower(): v for k, v in rec["fields"].items()}
        return {c: lower.get(c.lower()) for c in cols}
    return {c: rec["values"][i] if i < len(rec["values"]) else None
            for i, c in enumerate(cols)}


def export_wechat(db_path: str | Path, out_dir: str | Path) -> dict:
    """导出电脑微信明文库的联系人/聊天记录（含已删除恢复行）。

    结构不匹配时回退通用导出。返回报告 dict。
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    conn = open_readonly(db_path)
    try:
        contact_hit = _find_contact_table(conn)
        message_tables = _find_message_tables(conn)
        if contact_hit is None and not message_tables:
            report = export_chat(db_path, out)
            report["mode"] = "generic"
            return report

        recovered = recover_deleted_records(db_path)
        name2id = _name2id_map(conn)
        report: dict = {"mode": "wechat", "files": []}

        # ---- 联系人
        if contact_hit is not None:
            table, amap = contact_hit
            cols = table_columns(conn, table)
            path = out / "wechat_contacts.csv"
            live = rec_count = 0
            with path.open("w", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, fieldnames=_CONTACT_OUT)
                w.writeheader()
                for row in conn.execute(f'SELECT * FROM "{table}"'):
                    row = dict(row)
                    live += 1
                    w.writerow({
                        **{k: _cell(row.get(amap[k])) if k in amap else ""
                           for k in _CONTACT_OUT[:9]},
                        "_status": "现存", "_source": "", "_confidence": "",
                        "_note": "",
                    })
                for rec in _recovered_for(recovered, table):
                    row = _fields_case_insensitive(rec, cols)
                    username = row.get(amap["username"]) if "username" in amap else None
                    if not username:
                        continue  # 无 username 的残留多半不是联系人
                    rec_count += 1
                    w.writerow({
                        **{k: _cell(row.get(amap[k])) if k in amap else ""
                           for k in _CONTACT_OUT[:9]},
                        "_status": "已删除恢复",
                        "_source": "/".join(rec["sources"]),
                        "_confidence": rec["confidence"],
                        "_note": rec["note"],
                    })
            report["contacts"] = {"table": table, "live": live,
                                  "recovered_deleted": rec_count}
            report["files"].append(str(path))

        # ---- 聊天记录
        if message_tables:
            # Msg_<md5> 反查会话对象：靠已知 username 计算 md5 对照
            md5_to_name = {
                hashlib.md5(name.encode("utf-8")).hexdigest(): name
                for name in name2id.values() if isinstance(name, str)
            }
            if contact_hit is not None:
                ctable, camap = contact_hit
                if "username" in camap:
                    for (username,) in conn.execute(
                            f'SELECT "{camap["username"]}" FROM "{ctable}"'):
                        if isinstance(username, str):
                            md5_to_name.setdefault(
                                hashlib.md5(username.encode("utf-8")).hexdigest(),
                                username)
            path = out / "wechat_messages.csv"
            live = rec_count = 0
            with path.open("w", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, fieldnames=_MESSAGE_OUT)
                w.writeheader()

                def write_msg(table: str, amap: dict, row: dict,
                              status: str, rec: dict | None) -> None:
                    suffix = table[4:] if table.startswith("Msg_") else ""
                    conversation = md5_to_name.get(suffix, suffix)
                    if not conversation and "talker" in amap:
                        conversation = _cell(row.get(amap["talker"]))
                    sender_id = row.get(amap["real_sender_id"]) \
                        if "real_sender_id" in amap else None
                    sender = name2id.get(sender_id, _cell(sender_id)) \
                        if sender_id is not None else ""
                    create_time = row.get(amap["create_time"]) \
                        if "create_time" in amap else None
                    w.writerow({
                        "conversation": conversation,
                        "local_id": _cell(row.get(amap["local_id"]))
                        if "local_id" in amap else "",
                        "server_id": _cell(row.get(amap["server_id"]))
                        if "server_id" in amap else "",
                        "sender": sender,
                        "create_time": _cell(create_time),
                        "create_time_iso": _time_iso(create_time),
                        "local_type": _cell(row.get(amap["local_type"]))
                        if "local_type" in amap else "",
                        "content": _content_text(row, amap),
                        "_status": status,
                        "_source": "/".join(rec["sources"]) if rec else "",
                        "_confidence": rec["confidence"] if rec else "",
                        "_note": rec["note"] if rec else "",
                    })

                for table, amap in message_tables:
                    order = ""
                    if "create_time" in amap:
                        order = f' ORDER BY "{amap["create_time"]}"'
                        if "local_id" in amap:
                            order += f', "{amap["local_id"]}"'
                    for row in conn.execute(f'SELECT * FROM "{table}"{order}'):
                        live += 1
                        write_msg(table, amap, dict(row), "现存", None)
                for table, amap in message_tables:
                    cols = table_columns(conn, table)
                    for rec in _recovered_for(recovered, table):
                        row = _fields_case_insensitive(rec, cols)
                        rec_count += 1
                        write_msg(table, amap, row, "已删除恢复", rec)
            report["messages"] = {"tables": [t for t, _ in message_tables],
                                  "live": live, "recovered_deleted": rec_count}
            report["files"].append(str(path))
        return report
    finally:
        conn.close()
