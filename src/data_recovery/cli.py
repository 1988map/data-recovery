"""命令行入口：chat / wechat / wechat-android / contacts / calllog / carve 子命令。"""
from __future__ import annotations

import argparse
import json
import sys

from .carve import carve_path
from .contacts import export_calllog, export_contacts
from .sqlite_recovery import export_chat
from .wechat_android import run_wechat_android
from .wechat_pc import export_wechat


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="data-recovery",
        description="手机数据恢复工具（开源重写版）：聊天/通讯录/通话记录导出与文件找回。"
                    "仅处理你自己设备的数据。",
    )
    sub = p.add_subparsers(dest="command", required=True)

    c = sub.add_parser("chat", help="聊天恢复：通用表扫描导出 + 已删除记录恢复 + 疑似已删除文本")
    c.add_argument("db", help="未加密的 SQLite 数据库文件（如已解密的微信/QQ 本地库）")
    c.add_argument("-o", "--out", default="output/chat", help="输出目录")

    c = sub.add_parser("wechat", help="电脑微信明文库专用解析：联系人/聊天记录导出（含已删除恢复，结构不匹配时通用导出）")
    c.add_argument("db", help="已解密的电脑微信 contact/message 数据库文件")
    c.add_argument("-o", "--out", default="output/wechat", help="输出目录")

    c = sub.add_parser(
        "wechat-android",
        help="安卓微信备份一条龙：小米 .bak/Android .ab 流式提取 -> 密钥提取 -> "
             "SQLCipher/WAL 解密 -> 已删好友导出（仅限本人合法备份自救）",
    )
    c.add_argument("backup", help="小米 MIUI/HyperOS .bak 或 Android .ab 备份文件")
    c.add_argument("-o", "--out", default="output/wechat-android", help="输出目录")
    c.add_argument("--keyword", help="按关键词过滤已删好友（备注/昵称/微信号/手机号线索）")
    c.add_argument("--gender", choices=("男", "女", "未知"), help="按性别过滤")
    c.add_argument("--region", help="按地区子串过滤（如 ExampleCity）")
    c.add_argument("--since-days", type=int, help="只看近 N 天（按 fake_ 时间锚点近似）")
    c.add_argument("--moments-keywords", help="朋友圈关键词，逗号分隔（如 示例词甲,示例词乙）")
    c.add_argument("--backend", choices=("auto", "cryptography", "pycryptodome", "pure_python"),
                   default="auto", help="AES 后端（大库建议装 cryptography）")
    c.add_argument("--no-replay-wal", action="store_true", help="不回放 EnMicroMsg.db-wal")
    c.add_argument("--uin", help="手动指定 UIN（备份配置里取不到时）")
    c.add_argument("--external-db", help="单独提取的 EnMicroMsg.db 路径（备份内没有时）")
    c.add_argument("--cleanup-work", action="store_true", help="导出后删除临时工作目录")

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
        elif args.command == "wechat":
            report = export_wechat(args.db, args.out)
        elif args.command == "wechat-android":
            report = run_wechat_android(
                args.backup,
                args.out,
                keyword=args.keyword,
                gender=args.gender,
                region=args.region,
                since_days=args.since_days,
                moments_keywords=(
                    [k.strip() for k in args.moments_keywords.split(",") if k.strip()]
                    if args.moments_keywords else None
                ),
                backend=args.backend,
                replay_wal=not args.no_replay_wal,
                uin=args.uin,
                external_db=args.external_db,
                cleanup_work=args.cleanup_work,
            )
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
