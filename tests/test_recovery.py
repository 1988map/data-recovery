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
from data_recovery.sqlite_recovery import export_chat, scan_deleted_text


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


if __name__ == "__main__":
    unittest.main()
