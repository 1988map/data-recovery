"""Comprehensive synthetic-data unit & end-to-end tests for data-recovery wechat-android.

All fixtures (MIUI .bak, Android .ab, XML prefs, KeyInfo.bin, SQLCipher DB,
encrypted WAL, SnsMicroMsg.db) are synthesized in-memory/tempdir with fictional
placeholders — zero real user data or identifiers.
"""

from __future__ import annotations

import io
import os
import sqlite3
import struct
import tarfile
import tempfile
import time
import unittest
import zlib
from pathlib import Path

from data_recovery.backup_extractor import (
    IOSBackupExtractor,
    extract_android_ab,
    extract_backup,
    extract_ios_backup,
    extract_miui_bak,
    inspect_backup_header,
)
from data_recovery.cli import main as cli_main
from data_recovery.wechat_android import TMP_MARKER_NAME, cleanup_temp_workspace, run_wechat_android
from data_recovery.wechat_android_forensics import (
    export_deleted_friends_csv,
    export_deleted_friends_markdown,
    export_moments_csv,
    export_moments_markdown,
    parse_lvbuff,
    query_deleted_friends,
    query_recent_added_friends,
    scan_raw_deleted_fragments,
    search_sns_moments,
)
from data_recovery.wechat_android_crypto import (
    AES256Backend,
    PurePythonAES256,
    SQLCipherParams,
    WECHAT_KEYINFO_RC4_KEY,
    compute_user_dir_hash,
    decrypt_sqlcipher_db,
    decrypt_sqlcipher_wal,
    derive_aes_key,
    derive_wechat_db_password,
    discover_key_material,
    extract_device_id_from_compatible_info,
    extract_device_id_from_keyinfo,
    extract_uin_from_xml,
    probe_sqlcipher_params,
    rc4_crypt,
    replay_decrypted_wal_to_db,
)

# Synthetic constants (100% fictional)
SYNTH_UIN = "990000123"
SYNTH_DEVICE_ID = "SYNTHDEV0000CAFE"
SYNTH_DIR_HASH = compute_user_dir_hash(SYNTH_UIN)
SYNTH_PASSWORD = derive_wechat_db_password(SYNTH_DEVICE_ID, SYNTH_UIN)


def _make_lvbuff(sex: int, region: str = "", phone: str = "", signature: str = "") -> bytes:
    """Synthesize a WeChat rcontact.lvbuff binary blob matching verified layout."""
    buf = bytearray()
    buf.append(0x7B)
    buf.extend(struct.pack(">II", 0, sex))
    buf.extend(b"\x00" * 8)
    if region:
        buf.extend(f"CN_{region}k".encode("utf-8"))
        buf.append(0x00)
    if phone:
        buf.extend(phone.encode("utf-8"))
        buf.append(0x00)
    if signature:
        buf.extend(signature.encode("utf-8"))
        buf.append(0x00)
    return bytes(buf)


def _encrypt_sqlite_to_sqlcipher3(
    plain_db_path: Path,
    enc_db_path: Path,
    password: str,
    params: SQLCipherParams = SQLCipherParams(page_size=1024, kdf_iter=4000, reserve_size=16),
    salt: bytes | None = None,
    backend: str = "auto",
) -> bytes:
    """Encrypt a plaintext SQLite DB (already created with matching page_size & reserve=16) into SQLCipher 3."""
    ps = params.page_size
    res = params.reserve_size
    data_len = ps - res
    raw = bytearray(plain_db_path.read_bytes())
    assert len(raw) % ps == 0, "Plaintext DB must align to page_size"
    total_pages = len(raw) // ps

    if salt is None:
        salt = b"\x11\x22\x33\x44\x55\x66\x77\x88\x99\xaa\xbb\xcc\xdd\xee\xff\x01"
    key = derive_aes_key(password, salt, params.kdf_iter)
    aes = AES256Backend(key, preferred=backend)

    # Ensure page 1 header has reserve byte = res at offset 20 (index 20)
    raw[20] = res

    out = bytearray(len(raw))
    # Page 1: salt [0:16] + enc(raw[16:data_len]) + iv [data_len:ps]
    iv1 = b"\xa1" * 16
    out[:16] = salt
    out[16:data_len] = aes.encrypt_cbc(bytes(raw[16:data_len]), iv1)
    out[data_len : data_len + 16] = iv1

    # Pages 2..N
    for p in range(1, total_pages):
        off = p * ps
        iv = struct.pack(">QQ", p, p ^ 0x5A5A5A5A5A5A5A5A)
        out[off : off + data_len] = aes.encrypt_cbc(bytes(raw[off : off + data_len]), iv)
        out[off + data_len : off + data_len + 16] = iv

    enc_db_path.write_bytes(out)
    return salt


def _build_synthetic_plain_db(db_path: Path, wal_extra_contact: bool = False) -> tuple[Path, bytes | None]:
    """Create a synthetic EnMicroMsg-like SQLite DB with page_size=1024 and reserve=16.

    If wal_extra_contact=True, also returns an unencrypted WAL payload representing a
    committed transaction that updates the DB with one extra deleted contact.
    """
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA page_size = 1024")
    # SQLite allows setting reserve via file control or keeping 0 and testing reserve=16;
    # here we create normal tables and leave >16 bytes free on every page so reserve=16 is valid.
    conn.execute(
        """
        CREATE TABLE rcontact (
            username TEXT PRIMARY KEY,
            alias TEXT,
            conRemark TEXT,
            nickname TEXT,
            pyInitial TEXT,
            quanPin TEXT,
            conRemarkPYFull TEXT,
            conRemarkPYShort TEXT,
            type INTEGER,
            encryptUsername TEXT,
            lvbuff BLOB
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE DeletedConversationInfo (
            userName TEXT,
            lastSeq INTEGER,
            reserved1 INTEGER,
            reserved2 INTEGER,
            reserved3 TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE message (
            msgId INTEGER PRIMARY KEY,
            talker TEXT,
            createTime INTEGER,
            isSend INTEGER,
            type INTEGER,
            content TEXT
        )
        """
    )
    conn.execute("CREATE TABLE fmessage_conversation (talker TEXT, displayName TEXT, fmsgContent TEXT, state INTEGER, lastModifiedTime INTEGER)")
    conn.execute("CREATE TABLE fmessage_msginfo (talker TEXT, msgContent TEXT, createTime INTEGER)")
    conn.execute("CREATE TABLE chatroom (chatroomname TEXT, memberlist TEXT, displayname TEXT)")
    conn.execute("CREATE TABLE img_flag (username TEXT, reserved1 TEXT, reserved2 TEXT)")

    t_old = 1735689600000  # 2025-01-01
    t_recent = 1796083200000  # 2026-12-01
    t_latest = 1798416000000  # 2026-12-28

    # Anchor rows + contacts
    rows = [
        ("fake_" + str(t_old), "", "", "", "", "", "", "", 0, "", None),
        (
            "wxid_synth_old001",
            "synth_old_alias",
            "老同学张测",
            "云端漫步",
            "YDMB",
            "yunduanmanbu",
            "laotongxuezhangce",
            "ltxzc",
            0,
            "",
            _make_lvbuff(1, "Example_Othercity", "13800001111"),
        ),
        ("fake_" + str(t_recent), "", "", "", "", "", "", "", 0, "", None),
        (
            "wxid_synth_del002",
            "synth_km_002",
            "测试赵峰",
            "山野清风",
            "SYQF",
            "shanyeqingfeng",
            "ceshizhaofeng",
            "cszf",
            0,
            "",
            _make_lvbuff(1, "Example_Sampleng", "13900002222", "周末爱示例词甲"),
        ),
        (
            "wxid_synth_del003",
            "synth_f_003",
            "测试林琳",
            "花开半夏",
            "HKBX",
            "huakaibanxia",
            "ceshilinlin",
            "csll",
            0,
            "",
            _make_lvbuff(2, "Example_Sampleng"),
        ),
        (
            "999000111222@openim",
            "",
            "",
            "测试企微顾问",
            "",
            "",
            "",
            "",
            0,
            "",
            _make_lvbuff(0, ""),
        ),
        (
            "wxid_synth_active01",
            "synth_act_01",
            "在列好友周明",
            "明月",
            "MY",
            "mingyue",
            "zailiehaoyouzhouming",
            "zlhyzm",
            3,
            "",
            _make_lvbuff(1, "Example_Sampleng"),
        ),
        (
            "wxid_synth_group_stranger",
            "",
            "",
            "群路人甲",
            "",
            "",
            "",
            "",
            4,
            "",
            _make_lvbuff(1, "Example_Sampleng"),
        ),
        ("fake_" + str(t_latest), "", "", "", "", "", "", "", 0, "", None),
    ]
    conn.executemany(
        "INSERT INTO rcontact VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.executemany(
        "INSERT INTO DeletedConversationInfo VALUES (?,?,?,?,?)",
        [
            ("wxid_synth_old001", 0, None, 0, None),
            ("wxid_synth_del003", 0, None, 0, None),
            ("wxid_synth_del002", 0, None, 0, None),
            ("999000111222@openim", 0, None, 0, None),
            ("wxid_synth_active01", 100, None, 0, None),  # still active -> must be filtered out
        ],
    )
    conn.executemany(
        "INSERT INTO message VALUES (?,?,?,?,?,?)",
        [
            (1, "wxid_synth_active01", t_latest - 3600000, 0, 10000, "你已添加了明月，现在可以开始聊天了。"),
            (2, "wxid_synth_active01", t_latest - 1800000, 1, 1, "你好，周末有空吗"),
            # Deleted fragment test row: insert then delete without VACUUM!
            (3, "wxid_synth_frag99", t_latest - 900000, 0, 1, "wxid_synth_frag99 约去示例地徒步吃合成示例词丙"),
        ],
    )
    conn.commit()
    conn.execute("PRAGMA secure_delete = OFF")  # 本机 SQLite 默认 ON 会清零残留
    conn.execute("DELETE FROM message WHERE msgId = 3")
    conn.commit()
    conn.close()

    # Reserve 16 bytes at end of each page cleanly by rewriting only if last 16 bytes are unused
    # (for our small synthetic tables, let's verify or pad with VACUUM? Actually create fresh DB
    # using standard SQLite: pages have zeroed unused gaps only in middle, while cell content grows
    # from the bottom of the page! To test reserve=16 properly like real SQLCipher, we use SQLite's
    # built-in page reserve via `sqlite3` -> OR even better: test reserve=16 on a DB that actually
    # leaves 16 bytes reserved by building via a helper? Wait: SQLite reads byte 20 of page 1 as
    # `reserved_space` and respects it whenever writing new pages!)
    # Let's properly set byte 20 = 16 on an EMPTY 1-page DB BEFORE creating tables, then SQLite
    # itself guarantees EVERY page leaves the trailing 16 bytes reserved!
    return db_path, None


def _create_db_with_reserve16(db_path: Path, wal_extra_contact: bool = False) -> tuple[bytes, bytes | None]:
    """Create a genuine SQLite DB where SQLite itself maintains page_size=1024 & reserve=16."""
    # Step 1: Create minimal 1-page DB with page_size=1024, set header[20]=16 and page-1 cell start=1008.
    c0 = sqlite3.connect(db_path)
    try:
        c0.execute("PRAGMA page_size = 1024")
        c0.execute("VACUUM")
    finally:
        c0.close()

    raw = bytearray(db_path.read_bytes())
    assert len(raw) == 1024 and raw[100] == 0x0D
    raw[20] = 16  # Reserved space per page = 16 bytes
    raw[105:107] = struct.pack(">H", 1024 - 16)  # Empty B-tree cell content start = usable_size
    db_path.write_bytes(raw)

    # Step 2: Populate tables — SQLite now respects reserve=16 on every page!
    _build_synthetic_plain_db(db_path)

    # Verify SQLite integrity before encrypting
    c_chk = sqlite3.connect(db_path)
    assert c_chk.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    c_chk.close()

    base_bytes = db_path.read_bytes()
    wal_bytes = None

    if wal_extra_contact:
        # Switch to WAL mode, insert an extra deleted contact without checkpointing, capture -wal!
        c_wal = sqlite3.connect(db_path)
        c_wal.execute("PRAGMA journal_mode = WAL")
        c_wal.execute("PRAGMA wal_autocheckpoint = 0")
        c_wal.commit()
        # Capture base snapshot BEFORE the WAL transaction (with WAL header bytes 02 02)
        c_wal.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        base_bytes = db_path.read_bytes()

        c_wal.execute(
            "INSERT INTO rcontact VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "wxid_synth_wal009",
                "synth_wal_alias",
                "热备新增删友",
                "热备昵称",
                "RBNC",
                "rebeinicheng",
                "rebeixinzengshanyou",
                "rbxzsy",
                0,
                "",
                _make_lvbuff(1, "Example_Sampleng", "13700009999"),
            ),
        )
        c_wal.execute(
            "INSERT INTO DeletedConversationInfo VALUES (?,?,?,?,?)",
            ("wxid_synth_wal009", 0, None, 0, None),
        )
        c_wal.commit()
        wal_path = Path(str(db_path) + "-wal")
        wal_bytes = wal_path.read_bytes()
        c_wal.close()

    return base_bytes, wal_bytes


def _encrypt_wal_bytes(
    plain_wal: bytes,
    salt: bytes,
    password: str,
    params: SQLCipherParams = SQLCipherParams(page_size=1024, kdf_iter=4000, reserve_size=16),
    backend: str = "auto",
) -> bytes:
    ps = params.page_size
    res = params.reserve_size
    data_len = ps - res
    frame_size = 24 + ps
    frame_count = (len(plain_wal) - 32) // frame_size

    key = derive_aes_key(password, salt, params.kdf_iter)
    aes = AES256Backend(key, preferred=backend)

    out = bytearray(32 + frame_count * frame_size)
    out[:32] = plain_wal[:32]
    for idx in range(frame_count):
        foff = 32 + idx * frame_size
        out[foff : foff + 24] = plain_wal[foff : foff + 24]
        pgno = struct.unpack(">I", plain_wal[foff : foff + 4])[0]
        poff = foff + 24
        iv = struct.pack(">QQ", 0xBEEF0000 + idx, pgno)
        if pgno == 1:
            out[poff : poff + 16] = salt
            out[poff + 16 : poff + data_len] = aes.encrypt_cbc(
                plain_wal[poff + 16 : poff + data_len], iv
            )
        else:
            out[poff : poff + data_len] = aes.encrypt_cbc(plain_wal[poff : poff + data_len], iv)
        out[poff + data_len : poff + data_len + 16] = iv
    return bytes(out)


def _build_synthetic_sns_db(sns_path: Path) -> None:
    conn = sqlite3.connect(sns_path)
    conn.execute("CREATE TABLE SnsInfo (snsId INTEGER, userName TEXT, createTime INTEGER, content BLOB)")
    conn.executemany(
        "INSERT INTO SnsInfo VALUES (?,?,?,?)",
        [
            (1, "wxid_synth_del002", 1775000000, b"\x0a\x20" + "周末去示例地示例词甲示例词乙真爽".encode("utf-8")),
            (2, "wxid_synth_del002", 1776000000, b"\x0a\x20" + "晚上又约了合成示例词丙".encode("utf-8")),
            (3, "wxid_synth_del003", 1777000000, b"\x0a\x20" + "闺蜜一起示例词乙".encode("utf-8")),
            (4, "wxid_synth_active01", 1778000000, b"\x0a\x20" + "今天去示例词甲了".encode("utf-8")),
        ],
    )
    conn.commit()
    conn.close()


def _make_tar_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as tf:
        for name, data in files.items():
            ti = tarfile.TarInfo(name=name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


class TestAESAndCrypto(unittest.TestCase):
    def test_fips197_aes256_vector(self) -> None:
        # Official NIST FIPS-197 Appendix C.3 AES-256 test vector
        key = bytes.fromhex("000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f")
        pt = bytes.fromhex("00112233445566778899aabbccddeeff")
        ct_expected = bytes.fromhex("8ea2b7ca516745bfeafc49904b496089")

        aes = PurePythonAES256(key)
        ct = aes.encrypt_block(pt)
        self.assertEqual(ct, ct_expected)
        self.assertEqual(aes.decrypt_block(ct), pt)

    def test_rc4_and_key_material_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sp = root / "apps" / "com.tencent.mm" / "sp"
            fdir = root / "apps" / "com.tencent.mm" / "f"
            rdir = root / "apps" / "com.tencent.mm" / "r" / "MicroMsg"
            sp.mkdir(parents=True)
            fdir.mkdir(parents=True)
            rdir.mkdir(parents=True)

            (sp / "auth_info_key_prefs.xml").write_text(
                f'<?xml version="1.0"?><map><int name="_auth_uin" value="{SYNTH_UIN}" /></map>',
                encoding="utf-8",
            )
            (fdir / "KeyInfo.bin").write_bytes(
                rc4_crypt(WECHAT_KEYINFO_RC4_KEY, (SYNTH_DEVICE_ID + "\n").encode("ascii"))
            )
            # Legacy CompatibleInfo.cfg synthetic fixture (key 258 = 0x00000102 + UTF string)
            fake_imei = b"860000000000001"
            (rdir / "CompatibleInfo.cfg").write_bytes(
                b"\xac\xed\x00\x05\x00\x00\x01\x02\x74" + struct.pack(">H", len(fake_imei)) + fake_imei
            )

            self.assertEqual(extract_uin_from_xml(sp / "auth_info_key_prefs.xml"), SYNTH_UIN)
            self.assertEqual(extract_device_id_from_keyinfo(fdir / "KeyInfo.bin"), SYNTH_DEVICE_ID)
            self.assertEqual(
                extract_device_id_from_compatible_info(rdir / "CompatibleInfo.cfg"),
                fake_imei.decode("ascii"),
            )

            km = discover_key_material(root)
            self.assertEqual(km.uin, SYNTH_UIN)
            self.assertEqual(km.user_dir_hash, SYNTH_DIR_HASH)
            self.assertEqual(km.candidates[0], ("KeyInfo.bin(RC4)", SYNTH_PASSWORD))


class TestBackupExtractor(unittest.TestCase):
    def test_miui_bak_streaming_and_android_ab(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            long_name = "apps/com.tencent.mm/r/MicroMsg/" + SYNTH_DIR_HASH + "/" + ("x" * 110) + "/EnMicroMsg.db"
            tar_data = _make_tar_bytes({
                "apps/com.tencent.mm/_manifest": b"manifest",
                "apps/com.tencent.mm/sp/auth_info_key_prefs.xml": b"<map/>",
                "apps/com.tencent.mm/f/KeyInfo.bin": b"12345678901234567",
                "apps/com.tencent.mm/r/cache/unrelated_blob.bin": b"Z" * 100000,
                long_name: b"FAKE_DB_BYTES",
            })

            # 1) MIUI .bak (exact 66-byte header matching Xiaomi HyperOS 4)
            miui_header = (
                b"MIUI BACKUP\n2\ncom.tencent.mm " + "微信".encode("utf-8") +
                b"\n102\n0\nANDROID BACKUP\n5\n0\nnone\n"
            )
            self.assertEqual(len(miui_header), 66)
            bak_path = tmp / "synth_miui.bak"
            bak_path.write_bytes(miui_header + tar_data)

            hdr = inspect_backup_header(bak_path)
            self.assertEqual(hdr.kind, "miui_bak")
            self.assertEqual(hdr.payload_offset, 66)
            self.assertFalse(hdr.compressed)
            self.assertEqual(hdr.encryption, "none")

            out_bak = tmp / "out_bak"
            res = extract_miui_bak(bak_path, out_bak)
            names = {p.name for p in res.extracted_files}
            self.assertEqual(names, {"auth_info_key_prefs.xml", "KeyInfo.bin", "EnMicroMsg.db"})
            self.assertFalse((out_bak / "apps/com.tencent.mm/r/cache/unrelated_blob.bin").exists())

            # 2) Android .ab (zlib compressed = 1)
            ab_path = tmp / "synth_android.ab"
            ab_path.write_bytes(b"ANDROID BACKUP\n5\n1\nnone\n" + zlib.compress(tar_data))
            out_ab = tmp / "out_ab"
            res_ab = extract_android_ab(ab_path, out_ab, include_main_db=False)
            self.assertEqual({p.name for p in res_ab.extracted_files}, {"auth_info_key_prefs.xml", "KeyInfo.bin"})

            # 3) Encrypted .ab raises NotImplementedError
            enc_ab = tmp / "enc.ab"
            enc_ab.write_bytes(b"ANDROID BACKUP\n5\n1\nAES-256\n" + b"\x00" * 64)
            with self.assertRaises(NotImplementedError):
                extract_backup(enc_ab, tmp / "out_enc")

            # 4) iOS placeholder raises NotImplementedError
            self.assertEqual(IOSBackupExtractor.STATUS, "PLACEHOLDER_UNTESTED")
            with self.assertRaises(NotImplementedError):
                extract_ios_backup(tmp, tmp / "out_ios")


class TestEndToEndDecryptForensicsCLI(unittest.TestCase):
    def test_sqlcipher_wal_replay_forensics_and_cli_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            plain_src = tmp / "plain_src.db"
            base_bytes, plain_wal = _create_db_with_reserve16(plain_src, wal_extra_contact=True)
            assert plain_wal is not None

            base_snapshot = tmp / "base_snapshot.db"
            base_snapshot.write_bytes(base_bytes)

            enc_db = tmp / "EnMicroMsg.db"
            salt = _encrypt_sqlite_to_sqlcipher3(base_snapshot, enc_db, SYNTH_PASSWORD, backend="pure_python")
            enc_wal = tmp / "EnMicroMsg.db-wal"
            enc_wal.write_bytes(_encrypt_wal_bytes(plain_wal, salt, SYNTH_PASSWORD, backend="pure_python"))

            sns_db = tmp / "SnsMicroMsg.db"
            _build_synthetic_sns_db(sns_db)

            # Package into synthetic MIUI .bak
            auth_xml = f'<?xml version="1.0"?><map><int name="_auth_uin" value="{SYNTH_UIN}" /></map>'.encode("utf-8")
            keyinfo = rc4_crypt(WECHAT_KEYINFO_RC4_KEY, (SYNTH_DEVICE_ID + "\n").encode("ascii"))
            tar_bytes = _make_tar_bytes({
                "apps/com.tencent.mm/sp/auth_info_key_prefs.xml": auth_xml,
                "apps/com.tencent.mm/f/KeyInfo.bin": keyinfo,
                f"apps/com.tencent.mm/r/MicroMsg/{SYNTH_DIR_HASH}/EnMicroMsg.db": enc_db.read_bytes(),
                f"apps/com.tencent.mm/r/MicroMsg/{SYNTH_DIR_HASH}/EnMicroMsg.db-wal": enc_wal.read_bytes(),
                f"apps/com.tencent.mm/r/MicroMsg/{SYNTH_DIR_HASH}/SnsMicroMsg.db": sns_db.read_bytes(),
            })
            miui_header = (
                b"MIUI BACKUP\n2\ncom.tencent.mm " + "微信".encode("utf-8") +
                b"\n102\n0\nANDROID BACKUP\n5\n0\nnone\n"
            )
            bak_file = tmp / "synthetic_wechat.bak"
            bak_file.write_bytes(miui_header + tar_bytes)

            # Run wechat-android pipeline (keep work dir to verify DB + WAL replay)
            out_dir = tmp / "out"
            work_dir = out_dir / "work"
            report = run_wechat_android(
                bak_file,
                out_dir,
                backend="pure_python",
                replay_wal=True,
                gender="男",
                moments_keywords=["示例词甲", "示例词乙", "示例词丙"],
            )
            self.assertEqual(report["backup_kind"], "miui_bak")
            self.assertTrue((work_dir / TMP_MARKER_NAME).is_file())
            self.assertTrue((out_dir / "deleted_friends.csv").is_file())
            self.assertTrue((out_dir / "deleted_friends.md").is_file())
            self.assertTrue((out_dir / "moments.md").is_file())
            self.assertEqual(report["moments_matches"], 1)

            # Verify decrypted DB integrity after WAL replay
            dec_db = work_dir / "EnMicroMsg_decrypted.db"
            conn = sqlite3.connect(f"file:{dec_db.resolve().as_posix()}?mode=ro", uri=True)
            ic = conn.execute("PRAGMA integrity_check").fetchall()
            conn.close()
            self.assertEqual(ic, [("ok",)])

            # Verify WAL-replayed deleted friend appears in query_deleted_friends!
            all_del = query_deleted_friends(dec_db)
            del_users = [r.username for r in all_del]
            self.assertIn("wxid_synth_wal009", del_users)
            self.assertIn("wxid_synth_del002", del_users)
            self.assertNotIn("wxid_synth_active01", del_users)
            self.assertNotIn("wxid_synth_group_stranger", del_users)

            # Filter by gender + region + since_days
            km_males = query_deleted_friends(dec_db, gender="男", region="Sampleng", since_days=365)
            km_users = {r.username for r in km_males}
            self.assertIn("wxid_synth_del002", km_users)
            self.assertIn("wxid_synth_wal009", km_users)
            self.assertNotIn("wxid_synth_del003", km_users)  # female
            self.assertNotIn("wxid_synth_old001", km_users)  # OtherCity + older than 365d

            # Verify lvbuff parser directly
            lv = parse_lvbuff(_make_lvbuff(1, "Example_Sampleng", "13900002222"))
            self.assertEqual(lv.gender_label, "男")
            self.assertEqual(lv.region, "Example_Sampleng")
            self.assertEqual(lv.phones, ("13900002222",))

            # Verify recent added friends
            added = query_recent_added_friends(dec_db)
            self.assertEqual(len(added), 1)
            self.assertEqual(added[0].username, "wxid_synth_active01")

            # Verify Moments cross-search (deleted male only)
            extracted_sns = work_dir / "extracted" / "apps" / "com.tencent.mm" / "r" / "MicroMsg" / SYNTH_DIR_HASH / "SnsMicroMsg.db"
            m_hits = search_sns_moments(
                extracted_sns,
                keywords=["示例词甲", "示例词乙", "示例词丙"],
                main_db_path=dec_db,
                gender="男",
                deleted_only=True,
            )
            self.assertEqual(len(m_hits), 1)
            self.assertEqual(m_hits[0].username, "wxid_synth_del002")
            self.assertEqual(set(m_hits[0].matched_keywords), {"示例词甲", "示例词乙", "示例词丙"})

            # Verify Moments CSV export
            m_csv = tmp / "moments.csv"
            export_moments_csv(m_hits, m_csv)
            self.assertIn("测试赵峰", m_csv.read_text(encoding="utf-8-sig"))

            # Verify raw unallocated fragment carving
            frag_hits = scan_raw_deleted_fragments(dec_db, "合成示例词丙")
            self.assertTrue(any("wxid_synth_frag99" in h.nearby_wxids for h in frag_hits))

            # Verify cleanup safety marker protection
            unmarked = tmp / "unmarked_user_dir"
            unmarked.mkdir()
            with self.assertRaises(PermissionError):
                cleanup_temp_workspace(unmarked, force=False)
            self.assertTrue(unmarked.exists())

            # One-click cleanup of marked work_dir
            self.assertTrue(cleanup_temp_workspace(work_dir))
            self.assertFalse(work_dir.exists())

            # Existing CLI entry: wechat-android subcommand end-to-end
            cli_out = tmp / "cli_out"
            rc = cli_main([
                "wechat-android", str(bak_file),
                "-o", str(cli_out),
                "--backend", "pure_python",
                "--gender", "男", "--region", "Sampleng",
                "--moments-keywords", "示例词甲,示例词乙",
                "--cleanup-work",
            ])
            self.assertEqual(rc, 0)
            self.assertTrue((cli_out / "deleted_friends.csv").is_file())
            self.assertTrue((cli_out / "moments.md").is_file())
            self.assertFalse((cli_out / "work").exists())


if __name__ == "__main__":
    unittest.main()
