"""安卓微信备份一条龙：.bak/.ab 流式提取 -> 密钥提取 -> SQLCipher/WAL 解密
-> 已删好友导出（可选朋友圈关键词交叉检索）。

仅限本人对自己设备的合法本地备份进行数据自救，100% 本地离线运行。
编排逻辑源自净室重写交付包的 pipeline，适配本仓库的报告字典风格。
"""
from __future__ import annotations

import shutil
from pathlib import Path

from .backup_extractor import extract_backup
from .wechat_android_crypto import (
    decrypt_sqlcipher_db,
    decrypt_sqlcipher_wal,
    discover_key_material,
    probe_sqlcipher_params,
    replay_decrypted_wal_to_db,
)
from .wechat_android_forensics import (
    export_deleted_friends_csv,
    export_deleted_friends_markdown,
    export_moments_markdown,
    query_deleted_friends,
    search_sns_moments,
)

TMP_MARKER_NAME = ".data_recovery_wechat_tmp"


def mark_temp_workspace(work_dir: str | Path) -> Path:
    """创建工作目录并写入安全标记，供一键清理识别。"""
    d = Path(work_dir)
    d.mkdir(parents=True, exist_ok=True)
    marker = d / TMP_MARKER_NAME
    marker.write_text("data-recovery wechat-android temporary workspace\n", encoding="utf-8")
    return marker


def cleanup_temp_workspace(work_dir: str | Path, force: bool = False) -> bool:
    """安全删除本工具创建的临时工作目录。

    无安全标记的目录默认拒绝删除（force=True 除外），防止误删用户文件。
    返回 True 表示已删除，False 表示目录不存在。
    """
    d = Path(work_dir)
    if not d.exists():
        return False
    if not (d / TMP_MARKER_NAME).is_file() and not force:
        raise PermissionError(
            f"拒绝删除 {d}：缺少安全标记 {TMP_MARKER_NAME}。"
            "确认是可丢弃的临时目录时请显式 force。"
        )
    shutil.rmtree(d)
    return True


def _find_extracted_file(root: Path, filename: str) -> Path | None:
    target = filename.lower()
    for p in root.rglob("*"):
        if p.is_file() and p.name.lower() == target:
            return p
    return None


def run_wechat_android(
    backup: str | Path,
    out_dir: str | Path,
    *,
    keyword: str | None = None,
    gender: str | None = None,
    region: str | None = None,
    since_days: int | None = None,
    moments_keywords: list[str] | None = None,
    backend: str = "auto",
    replay_wal: bool = True,
    uin: str | None = None,
    external_db: str | Path | None = None,
    cleanup_work: bool = False,
) -> dict:
    """执行安卓微信备份恢复一条龙，返回报告字典。

    out_dir 下生成：work/（临时提取与解密库，带安全标记）、
    deleted_friends.csv、deleted_friends.md，以及可选的 moments.md。
    cleanup_work=True 时导出后删除 work/ 临时目录。
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    work_dir = out / "work"
    mark_temp_workspace(work_dir)
    extracted_dir = work_dir / "extracted"
    decrypted_db = work_dir / "EnMicroMsg_decrypted.db"
    report: dict = {"backup": str(backup), "out_dir": str(out)}

    try:
        res = extract_backup(backup, extracted_dir, include_main_db=True)
        report["extracted_files"] = len(res.extracted_files)
        report["entries_scanned"] = res.total_entries_scanned
        report["backup_kind"] = res.header.kind

        enc_db = (
            Path(external_db)
            if external_db
            else _find_extracted_file(extracted_dir, "EnMicroMsg.db")
        )
        if enc_db is None or not enc_db.is_file():
            raise FileNotFoundError(
                "备份中未找到 EnMicroMsg.db；如已单独提取，请用 --external-db 指定。"
            )

        km = discover_key_material(extracted_dir, uin_override=uin)
        pw, params = probe_sqlcipher_params(
            enc_db, [c[1] for c in km.candidates], backend=backend
        )
        report["sqlcipher_params"] = {
            "page_size": params.page_size,
            "kdf_iter": params.kdf_iter,
            "reserve_size": params.reserve_size,
        }

        wal_file = _find_extracted_file(extracted_dir, "EnMicroMsg.db-wal")
        stats = decrypt_sqlcipher_db(
            enc_db,
            decrypted_db,
            password=pw,
            params=params,
            convert_wal_to_journal=not (wal_file and replay_wal),
            backend=backend,
        )
        report["decrypted_pages"] = stats.pages
        report["decrypt_mb_per_sec"] = stats.mb_per_sec
        report["aes_backend"] = stats.backend

        if wal_file and replay_wal:
            dec_wal = work_dir / "EnMicroMsg_decrypted.db-wal"
            decrypt_sqlcipher_wal(
                enc_db, wal_file, dec_wal, password=pw, params=params, backend=backend
            )
            txns, pages = replay_decrypted_wal_to_db(
                decrypted_db, dec_wal, page_size=params.page_size
            )
            report["wal_replayed"] = {"transactions": txns, "pages": pages}

        records = query_deleted_friends(
            decrypted_db,
            keyword=keyword,
            gender=gender,
            region=region,
            since_days=since_days,
        )
        csv_path = export_deleted_friends_csv(records, out / "deleted_friends.csv")
        md_path = export_deleted_friends_markdown(records, out / "deleted_friends.md")
        report["deleted_friends"] = len(records)
        report["outputs"] = [str(csv_path), str(md_path)]

        if moments_keywords:
            sns_db = _find_extracted_file(extracted_dir, "SnsMicroMsg.db")
            if sns_db:
                matches = search_sns_moments(
                    sns_db,
                    keywords=moments_keywords,
                    main_db_path=decrypted_db,
                    gender=gender,
                    deleted_only=True,
                )
                moments_path = export_moments_markdown(matches, out / "moments.md")
                report["moments_matches"] = len(matches)
                report["outputs"].append(str(moments_path))
            else:
                report["moments_matches"] = None
                report["moments_note"] = "备份中未找到 SnsMicroMsg.db，跳过朋友圈检索"
    finally:
        if cleanup_work:
            cleanup_temp_workspace(work_dir)
            report["work_cleaned"] = True

    return report
