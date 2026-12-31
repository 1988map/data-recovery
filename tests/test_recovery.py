import hashlib
import shutil
import sqlite3
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from data_recovery.carve import carve_bytes, carve_path
from data_recovery.contacts import export_calllog, export_contacts
from data_recovery.record_recovery import recover_deleted_records
from data_recovery.sqlite_recovery import export_chat, scan_deleted_text
from data_recovery.wechat_pc import export_wechat


def make_chat_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA secure_delete=OFF")
    conn.execute("CREATE TABLE message (id INTEGER PRIMARY KEY, talker TEXT, content TEXT)")
    conn.execute("INSERT INTO message VALUES (1, 'alice', 'hello-live-message')")
    conn.execute(
        "INSERT INTO message VALUES (2, 'bob', 'this-secret-was-deleted-12345')"
    )
    conn.commit()
    conn.execute("DELETE FROM message WHERE id=2")
    conn.commit()
    conn.close()


class TestSqliteRecovery(unittest.TestCase):
    def test_deleted_text_found_live_excluded(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "chat.db"
            make_chat_db(db)
            deleted = scan_deleted_text(db)
            joined = "\n".join(deleted)
            self.assertIn("this-secret-was-deleted-12345", joined)
            self.assertNotIn("hello-live-message", joined)

    def test_export_chat_files(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "chat.db"
            make_chat_db(db)
            out = Path(td) / "out"
            report = export_chat(db, out)
            self.assertEqual(report["tables"]["message"], 1)
            self.assertTrue((out / "message.csv").exists())
            self.assertTrue((out / "index.html").exists())
            self.assertIn(
                "this-secret-was-deleted-12345",
                (out / "suspected_deleted_texts.txt").read_text(encoding="utf-8"),
            )


class TestContactsCalllog(unittest.TestCase):
    def _db(self, td: str) -> Path:
        db = Path(td) / "contacts.db"
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE contacts (display_name TEXT, number TEXT, email TEXT)"
        )
        conn.execute("INSERT INTO contacts VALUES ('张三', '13800000000', 'z@example.com')")
        conn.execute(
            "CREATE TABLE calls (name TEXT, number TEXT, date INTEGER, duration INTEGER, type INTEGER)"
        )
        conn.execute("INSERT INTO calls VALUES ('张三', '13800000000', 1700000000, 65, 1)")
        conn.commit()
        conn.close()
        return db

    def test_contacts_vcard(self):
        with tempfile.TemporaryDirectory() as td:
            report = export_contacts(self._db(td), Path(td) / "out")
            self.assertEqual(report["mode"], "vcard")
            self.assertEqual(report["contacts"], 1)
            vcf = Path(report["files"][0]).read_text(encoding="utf-8")
            self.assertIn("FN:张三", vcf)
            self.assertIn("TEL;TYPE=CELL:13800000000", vcf)

    def test_calllog_csv(self):
        with tempfile.TemporaryDirectory() as td:
            report = export_calllog(self._db(td), Path(td) / "out")
            self.assertEqual(report["mode"], "calllog")
            self.assertEqual(report["records"], 1)

    def test_generic_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "odd.db"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE weird (a TEXT, b TEXT)")
            conn.execute("INSERT INTO weird VALUES ('x', 'y')")
            conn.commit()
            conn.close()
            report = export_contacts(db, Path(td) / "out")
            self.assertEqual(report["mode"], "generic")
            self.assertTrue((Path(td) / "out" / "weird.csv").exists())


def fake_jpeg(payload: bytes = b"\x00" * 32) -> bytes:
    return b"\xff\xd8\xff\xe0" + payload + b"\xff\xd9"


def fake_mp4() -> bytes:
    ftyp_body = b"isom" + struct.pack(">I", 512) + b"isomiso2"
    ftyp = struct.pack(">I", 8 + len(ftyp_body)) + b"ftyp" + ftyp_body
    mdat = struct.pack(">I", 8 + 16) + b"mdat" + b"\x01" * 16
    return ftyp + mdat


class TestCarve(unittest.TestCase):
    def test_embedded_jpeg_and_png(self):
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20 + b"IEND\xaeB`\x82"
        blob = b"GARBAGE" * 10 + fake_jpeg() + b"junk" + png + b"tail"
        found = carve_bytes(blob)
        exts = [e for e, _, _ in found]
        self.assertEqual(exts, ["jpg", "png"])
        self.assertEqual(found[0][2], fake_jpeg())

    def test_mp4_and_zip_and_pdf(self):
        with tempfile.TemporaryDirectory() as td:
            zp = Path(td) / "a.zip"
            with zipfile.ZipFile(zp, "w") as z:
                z.writestr("hello.txt", "world")
            blob = b"xx" + fake_mp4() + b"yy" + zp.read_bytes() + b"%PDF-1.4 body %%EOF"
            exts = [e for e, _, _ in carve_bytes(blob)]
            self.assertEqual(exts, ["mp4", "zip", "pdf"])

    def test_carve_path_report(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "dump.bin"
            src.write_bytes(b"\x00" * 100 + fake_jpeg(b"\x11" * 50))
            out = Path(td) / "out"
            report = carve_path(src, out)
            self.assertEqual(report["recovered"], 1)
            self.assertEqual(report["by_type"], {"jpg": 1})
            self.assertTrue((out / "recovered_0001.jpg").exists())


def make_rows_db(path: Path, n: int = 15, secure_delete: str = "OFF") -> None:
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA secure_delete={secure_delete}")
    conn.execute("PRAGMA page_size=1024")
    conn.execute(
        "CREATE TABLE message (id INTEGER PRIMARY KEY, talker TEXT, content TEXT)")
    for i in range(1, n + 1):
        conn.execute("INSERT INTO message VALUES (?,?,?)",
                     (i, f"user{i}", f"message-content-{i}-paddingpadding"))
    conn.commit()
    conn.close()


class TestRecordRecovery(unittest.TestCase):
    def test_unallocated_intact_cell(self):
        # 删除内容区起始处的行（最后插入），完整 cell 残留在未分配空间
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "chat.db"
            make_rows_db(db)
            conn = sqlite3.connect(db)
            conn.execute("PRAGMA secure_delete=OFF")
            conn.execute("DELETE FROM message WHERE id=15")
            conn.commit(); conn.close()
            recs = recover_deleted_records(db)
            self.assertEqual(len(recs), 1)
            rec = recs[0]
            self.assertEqual(rec["table"], "message")
            self.assertEqual(rec["rowid"], 15)
            self.assertEqual(rec["fields"]["talker"], "user15")
            self.assertEqual(rec["source"], "未分配空间")
            self.assertEqual(rec["confidence"], "高")

    def test_freeblock_reconstruct_adjacent_deletes(self):
        # 相邻多行删除合并为大 freeblock，每个 cell 头 4 字节被覆盖，
        # 靠表结构重构字段，rowid 丢失、置信度中
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "chat.db"
            make_rows_db(db)
            conn = sqlite3.connect(db)
            conn.execute("PRAGMA secure_delete=OFF")
            conn.execute("DELETE FROM message WHERE id IN (5,6,7)")
            conn.commit(); conn.close()
            recs = recover_deleted_records(db)
            talkers = sorted(r["fields"]["talker"] for r in recs)
            self.assertEqual(talkers, ["user5", "user6", "user7"])
            for rec in recs:
                self.assertEqual(rec["table"], "message")
                self.assertIsNone(rec["rowid"])
                self.assertEqual(rec["source"], "freeblock空闲块")
                self.assertEqual(rec["confidence"], "中")
                self.assertIn("rowid已丢失", rec["note"])

    def test_freeblock_reconstruct_single_delete(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "chat.db"
            make_rows_db(db)
            conn = sqlite3.connect(db)
            conn.execute("PRAGMA secure_delete=OFF")
            conn.execute("DELETE FROM message WHERE id=5")
            conn.commit(); conn.close()
            recs = recover_deleted_records(db)
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0]["fields"]["content"],
                             "message-content-5-paddingpadding")

    def test_freelist_drop_table(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "t.db"
            conn = sqlite3.connect(db)
            conn.execute("PRAGMA secure_delete=OFF")
            conn.execute("PRAGMA page_size=1024")
            conn.execute("CREATE TABLE keep (id INTEGER PRIMARY KEY, v TEXT)")
            conn.execute(
                "CREATE TABLE gone (id INTEGER PRIMARY KEY, name TEXT, note TEXT)")
            for i in range(1, 30):
                conn.execute("INSERT INTO gone VALUES (?,?,?)",
                             (i, f"person-{i}", f"note-for-person-{i}-xxxxxxxxxx"))
            conn.execute("INSERT INTO keep VALUES (1,'alive')")
            conn.commit()
            conn.execute("DROP TABLE gone")
            conn.commit(); conn.close()
            recs = recover_deleted_records(db)
            names = {r["values"][1] for r in recs}
            self.assertEqual(names, {f"person-{i}" for i in range(1, 30)})
            self.assertTrue(all(r["source"] == "freelist空闲页" for r in recs))
            # 表已删除、结构不存在，归属只能标未知/低置信
            self.assertTrue(all(r["table"] is None for r in recs))

    def test_wal_old_page(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "t.db"
            conn = sqlite3.connect(db)
            conn.execute("PRAGMA page_size=1024")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA secure_delete=OFF")
            conn.execute(
                "CREATE TABLE message (id INTEGER PRIMARY KEY, talker TEXT, content TEXT)")
            for i in range(1, 11):
                conn.execute("INSERT INTO message VALUES (?,?,?)",
                             (i, f"user{i}", f"wal-message-{i}-paddingpadding"))
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            conn.execute("DELETE FROM message WHERE id=5")
            conn.commit()
            copy = Path(td) / "copy.db"
            shutil.copy(db, copy)
            wal = Path(str(db) + "-wal")
            if wal.exists():
                shutil.copy(wal, Path(str(copy) + "-wal"))
            conn.close()
            recs = recover_deleted_records(copy)
            talkers = [r["fields"]["talker"] for r in recs if r["fields"]]
            self.assertIn("user5", talkers)
            self.assertTrue(any(r["source"] == "WAL旧页" for r in recs))

    def test_no_deletes_no_false_positives(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "chat.db"
            make_rows_db(db, n=30)
            self.assertEqual(recover_deleted_records(db), [])

    def test_secure_delete_recovers_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "chat.db"
            make_rows_db(db, secure_delete="ON")
            conn = sqlite3.connect(db)
            conn.execute("DELETE FROM message WHERE id IN (5,6,7,15)")
            conn.commit(); conn.close()
            self.assertEqual(recover_deleted_records(db), [])

    def test_export_chat_writes_recovered_csv(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "chat.db"
            make_rows_db(db)
            conn = sqlite3.connect(db)
            conn.execute("PRAGMA secure_delete=OFF")
            conn.execute("DELETE FROM message WHERE id=5")
            conn.commit(); conn.close()
            out = Path(td) / "out"
            report = export_chat(db, out)
            self.assertEqual(report["recovered_records"], 1)
            csv_text = (out / "recovered_records_message.csv").read_text(
                encoding="utf-8-sig")
            self.assertIn("user5", csv_text)
            self.assertIn("freeblock空闲块", csv_text)
            self.assertIn("已删除记录恢复",
                          (out / "index.html").read_text(encoding="utf-8"))


class TestWechatPc(unittest.TestCase):
    def test_contact_db_with_deleted_contact(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "contact.db"
            conn = sqlite3.connect(db)
            conn.execute("PRAGMA secure_delete=OFF")
            conn.execute(
                "CREATE TABLE contact (username TEXT, local_type INTEGER, "
                "alias TEXT, remark TEXT, nick_name TEXT, delete_flag INTEGER, "
                "big_head_url TEXT, small_head_url TEXT, description TEXT)")
            for i in range(1, 11):
                conn.execute(
                    "INSERT INTO contact VALUES (?,?,?,?,?,?,?,?,?)",
                    (f"wxid_friend{i}", 1, f"alias{i}", f"备注{i}", f"昵称{i}",
                     0, "http://x/big", "http://x/small", ""))
            conn.commit()
            conn.execute("DELETE FROM contact WHERE username='wxid_friend5'")
            conn.commit(); conn.close()
            out = Path(td) / "out"
            report = export_wechat(db, out)
            self.assertEqual(report["mode"], "wechat")
            self.assertEqual(report["contacts"]["live"], 9)
            self.assertEqual(report["contacts"]["recovered_deleted"], 1)
            csv_text = (out / "wechat_contacts.csv").read_text(encoding="utf-8-sig")
            self.assertIn("wxid_friend5", csv_text)
            self.assertIn("已删除恢复", csv_text)
            self.assertIn("昵称5", csv_text)

    def test_message_db_with_deleted_message(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "message_0.db"
            conn = sqlite3.connect(db)
            conn.execute("PRAGMA secure_delete=OFF")
            conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
            conn.execute("INSERT INTO Name2Id VALUES ('wxid_me')")
            conn.execute("INSERT INTO Name2Id VALUES ('wxid_friend5')")
            tbl = "Msg_" + hashlib.md5("wxid_friend5".encode()).hexdigest()
            conn.execute(
                f'CREATE TABLE "{tbl}" (local_id INTEGER, server_id INTEGER, '
                "local_type INTEGER, real_sender_id INTEGER, "
                "create_time INTEGER, message_content TEXT, "
                "compress_content BLOB)")
            for i in range(1, 11):
                conn.execute(
                    f'INSERT INTO "{tbl}" VALUES (?,?,?,?,?,?,?)',
                    (i, 1000 + i, 1, 2, 1700000000 + i * 60,
                     f"聊天内容第{i}条", None))
            conn.commit()
            conn.execute(f'DELETE FROM "{tbl}" WHERE local_id=5')
            conn.commit(); conn.close()
            out = Path(td) / "out"
            report = export_wechat(db, out)
            self.assertEqual(report["mode"], "wechat")
            self.assertEqual(report["messages"]["live"], 9)
            self.assertEqual(report["messages"]["recovered_deleted"], 1)
            csv_text = (out / "wechat_messages.csv").read_text(encoding="utf-8-sig")
            # 会话 md5 反查为 username，发送者经 Name2Id 解析
            self.assertIn("wxid_friend5", csv_text)
            self.assertIn("聊天内容第5条", csv_text)
            self.assertIn("已删除恢复", csv_text)

    def test_generic_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "odd.db"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE weird (a TEXT, b TEXT)")
            conn.execute("INSERT INTO weird VALUES ('x','y')")
            conn.commit(); conn.close()
            out = Path(td) / "out"
            report = export_wechat(db, out)
            self.assertEqual(report["mode"], "generic")
            self.assertTrue((out / "weird.csv").exists())


if __name__ == "__main__":
    unittest.main()
