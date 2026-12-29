"""命令行入口：chat / contacts / calllog / carve 四个子命令。"""
from __future__ import annotations

import argparse
import json
import sys

from .carve import carve_path
from .contacts import export_calllog, export_contacts
from .sqlite_recovery import export_chat


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="data-recovery",
        description="手机数据恢复工具（开源重写版）：聊天/通讯录/通话记录导出与文件找回。"
                    "仅处理你自己设备的数据。",
    )
    sub = p.add_subparsers(dest="command", required=True)

    c = sub.add_parser("chat", help="聊天恢复：通用表扫描导出 + 疑似已删除文本")
    c.add_argument("db", help="未加密的 SQLite 数据库文件（如已解密的微信/QQ 本地库）")
    c.add_argument("-o", "--out", default="output/chat", help="输出目录")

    c = sub.add_parser("contacts", help="通讯录导出 vCard（结构不匹配时通用 CSV）")
    c.add_argument("db", help="通讯录 SQLite 数据库文件")
    c.add_argument("-o", "--out", default="output/contacts", help="输出目录")

    c = sub.add_parser("calllog", help="通话记录导出 CSV（结构不匹配时通用 CSV）")
    c.add_argument("db", help="通话记录 SQLite 数据库文件")
    c.add_argument("-o", "--out", default="output/calllog", help="输出目录")

    c = sub.add_parser("carve", help="照片/视频/文件找回：文件头 carving")
    c.add_argument("src", help="要扫描的文件或目录（备份、镜像等）")
    c.add_argument("-o", "--out", default="output/carved", help="恢复文件输出目录")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "chat":
            report = export_chat(args.db, args.out)
        elif args.command == "contacts":
            report = export_contacts(args.db, args.out)
        elif args.command == "calllog":
            report = export_calllog(args.db, args.out)
        elif args.command == "carve":
            report = carve_path(args.src, args.out)
    except Exception as e:  # 给用户可读错误，不抛堆栈
        print(f"错误：{e}", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
