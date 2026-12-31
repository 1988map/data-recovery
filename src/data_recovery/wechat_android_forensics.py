"""Module 3: WeChat deleted-friend recovery, lvbuff parser, SnsMicroMsg search, and CSV/Markdown export.

Pure Python standard library implementation (sqlite3, csv, struct, re, datetime).
All database access is strictly read-only (`mode=ro`).
"""

from __future__ import annotations

import bisect
import csv
import datetime
import re
import sqlite3
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

SYSTEM_ACCOUNTS: frozenset[str] = frozenset({
    "",
    "filehelper",
    "weixin",
    "notifymessage",
    "fmessage",
    "qmessage",
    "qqmail",
    "newsapp",
    "mphelper",
    "medianote",
    "floatbottle",
    "tmessage",
    "lbsapp",
    "shakeapp",
    "feedsapp",
    "voipapp",
    "officialaccounts",
    "brandservice",
    "weixinguanhaozhushou",
    "unread_conv_list",
    "finder",
})

GENDER_MAP: dict[int, str] = {0: "未知", 1: "男", 2: "女"}

_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_REGION_RE = re.compile(r"CN_([A-Za-z]+)_([A-Za-z]+)")
_FAKE_TS_RE = re.compile(r"^fake_(\d{13})$")


@dataclass(frozen=True)
class LvBuffInfo:
    """Parsed metadata from WeChat rcontact.lvbuff binary blob."""

    gender_code: int  # 0=unknown, 1=male, 2=female
    gender_label: str
    region: str
    phones: tuple[str, ...]


@dataclass(frozen=True)
class DeletedContactRecord:
    """A recovered deleted/former WeChat contact entry."""

    source_seq: str  # e.g. "#965" (DeletedConversationInfo) or "rc:32602"
    approx_period: str
    username: str
    alias: str
    remark: str
    nickname: str
    contact_type: int | None
    gender: str
    region: str
    phones: str
    is_openim: bool


@dataclass(frozen=True)
class AddedFriendRecord:
    """A friend addition event extracted from system messages (message.type=10000)."""

    added_at: str
    timestamp_ms: int
    username: str
    alias: str
    remark: str
    nickname: str
    still_friend: bool


@dataclass(frozen=True)
class MomentsMatch:
    """A user matched in SnsMicroMsg.db SnsInfo posts."""

    username: str
    alias: str
    remark: str
    nickname: str
    status: str  # "好友" | "已删/非好友" | "未知"
    gender: str
    region: str
    matched_keywords: tuple[str, ...]
    post_count: int
    samples: tuple[tuple[str, str], ...]  # (YYYY-MM-DD, snippet)


@dataclass(frozen=True)
class RawFragmentHit:
    """A raw UTF-8 hit carved from decrypted DB bytes (including freelist/unallocated pages)."""

    offset_hex: str
    keyword: str
    nearby_wxids: tuple[str, ...]
    context: str


def _open_readonly(db_path: str | Path) -> sqlite3.Connection:
    p = Path(db_path).resolve()
    return sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)


def _clean_cell(text: str | None) -> str:
    if not text:
        return ""
    return text.replace("\r", " ").replace("\n", " ").replace("|", "/").strip()


def _trim_region_city(city: str) -> str:
    # WeChat lvbuff often has a 1-byte binary field/type marker immediately following City
    # (e.g. 'Samplengk', 'Othercityj') when scanned without length prefix.
    m = re.match(r"^([A-Z][a-z]+)", city)
    c = m.group(1) if m else city
    if len(c) >= 4 and re.search(r"(ng|an|en|in|un|ao|ou|ei|ai|uo|ie|ue|ia|ua|li|xi|he|hu|du|wu|yi|ya|ma|ha|sa|ta|na|la|ba|pa|fa|da|ga|ka|za|ca)[fghijklm]$", c):
        c = c[:-1]
    return c


def parse_lvbuff(blob: bytes | None) -> LvBuffInfo:
    """Parse gender, region (CN_Province_City), and phone hints from rcontact.lvbuff.

    Verified binary layout on Android WeChat:
    - blob[0] == 0x7B ('{')
    - blob[1:9] = two big-endian uint32 values (imgFlag, sex) where sex: 1=male, 2=female, 0=unknown
    - Embedded UTF-8 strings include length-prefixed region tags (`CN_<Province>_<City>`)
      and optional phone numbers.
    """
    if not blob:
        return LvBuffInfo(gender_code=0, gender_label="未知", region="", phones=())

    gender_code = 0
    if len(blob) >= 9 and blob[0] == 0x7B:
        _img_flag, sex_val = struct.unpack(">II", blob[1:9])
        if sex_val in (0, 1, 2):
            gender_code = sex_val

    region = ""
    cn_idx = blob.find(b"CN_")
    if cn_idx >= 2:
        slen = struct.unpack(">H", blob[cn_idx - 2 : cn_idx])[0]
        if 5 <= slen <= 64 and cn_idx + slen <= len(blob):
            cand = blob[cn_idx : cn_idx + slen].decode("utf-8", errors="ignore")
            m0 = _REGION_RE.fullmatch(cand)
            if m0:
                region = f"{m0.group(1)}_{m0.group(2)}"

    text = blob.decode("utf-8", errors="ignore")
    if not region:
        m = _REGION_RE.search(text)
        if m:
            prov = m.group(1)
            city = _trim_region_city(m.group(2))
            region = f"{prov}_{city}"

    phones = tuple(sorted(set(_PHONE_RE.findall(text))))
    return LvBuffInfo(
        gender_code=gender_code,
        gender_label=GENDER_MAP.get(gender_code, "未知"),
        region=region,
        phones=phones,
    )


class TimelineAnchorIndex:
    """Maps rcontact.rowid to approximate YYYY-MM dates using `fake_<13-digit-ms>` rows."""

    def __init__(self, anchors: Sequence[tuple[int, int]]) -> None:
        # Keep monotonically increasing (rowid, ts_ms) pairs from high-water mark onward
        sorted_a = sorted(anchors, key=lambda x: x[0])
        self._rowids = [a[0] for a in sorted_a]
        self._ts = [a[1] for a in sorted_a]

    @classmethod
    def from_connection(cls, conn: sqlite3.Connection) -> "TimelineAnchorIndex":
        anchors: list[tuple[int, int]] = []
        for rowid, uname in conn.execute(
            "SELECT rowid, username FROM rcontact WHERE username LIKE 'fake_%' ORDER BY rowid ASC"
        ):
            m = _FAKE_TS_RE.match(uname or "")
            if m:
                anchors.append((int(rowid), int(m.group(1))))
        return cls(anchors)

    @property
    def latest_ts_ms(self) -> int | None:
        return max(self._ts) if self._ts else None

    def approx_ym(self, rowid: int | None) -> str:
        if rowid is None or not self._rowids:
            return ""
        idx = bisect.bisect_left(self._rowids, rowid)
        if idx >= len(self._ts):
            idx = len(self._ts) - 1
        return datetime.datetime.fromtimestamp(self._ts[idx] / 1000.0).strftime("%Y-%m")

    def find_rowid_cutoff(self, cutoff_ts_ms: int) -> int | None:
        """Find the earliest rowid whose monotonic trailing anchor is >= cutoff_ts_ms."""
        if not self._rowids:
            return None
        # Walk backwards from the newest anchor to avoid recycled low rowids
        cutoff_rid: int | None = None
        for rid, tms in zip(reversed(self._rowids), reversed(self._ts)):
            if tms >= cutoff_ts_ms:
                cutoff_rid = rid
            else:
                break
        return cutoff_rid


def _is_non_personal_account(username: str) -> bool:
    if not username or username in SYSTEM_ACCOUNTS:
        return True
    if (
        username.startswith("gh_")
        or username.startswith("fake_")
        or username.startswith("phacct_")
        or username.endswith("@chatroom")
        or username.endswith("@kefu.openim")
        or username.endswith("@stranger")
    ):
        return True
    return False


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
    ).fetchone()
    return row is not None


def query_deleted_friends(
    db_path: str | Path,
    keyword: str | None = None,
    gender: str | None = None,
    region: str | None = None,
    include_openim: bool = True,
    since_days: int | None = None,
    limit: int | None = None,
) -> list[DeletedContactRecord]:
    """Query deleted/former WeChat friends from EnMicroMsg.db.

    Combines:
    1. DeletedConversationInfo (ordered by rowid DESC = newest deletion first)
    2. Remaining rcontact rows with `(type & 1) == 0 AND type != 4`
    """
    conn = _open_readonly(db_path)
    try:
        anchors = TimelineAnchorIndex.from_connection(conn)
        cutoff_rc_rowid: int | None = None
        cutoff_del_rowid: int | None = None

        if since_days is not None and anchors.latest_ts_ms is not None:
            cutoff_ts_ms = anchors.latest_ts_ms - since_days * 86400 * 1000
            cutoff_rc_rowid = anchors.find_rowid_cutoff(cutoff_ts_ms)

        records: list[DeletedContactRecord] = []
        seen: set[str] = set()

        if _table_exists(conn, "DeletedConversationInfo"):
            del_rows = conn.execute(
                """
                SELECT d.rowid, d.userName, c.rowid, c.alias, c.conRemark, c.nickname, c.type, c.lvbuff
                FROM DeletedConversationInfo d
                LEFT JOIN rcontact c ON c.username = d.userName
                ORDER BY d.rowid DESC
                """
            ).fetchall()

            if cutoff_rc_rowid is not None:
                # Locate earliest DeletedConversationInfo row whose c.rowid >= cutoff_rc_rowid
                matching_del_ids = [
                    r[0] for r in del_rows if r[2] is not None and r[2] >= cutoff_rc_rowid
                ]
                if matching_del_ids:
                    cutoff_del_rowid = min(matching_del_ids)

            for d_rid, uname, c_rid, alias, remark, nick, ctype, lvbuff in del_rows:
                if cutoff_del_rowid is not None and d_rid < cutoff_del_rowid:
                    continue
                if not uname or uname in seen or _is_non_personal_account(uname):
                    continue
                if ctype is not None and (ctype & 1) == 1:
                    continue  # Still an active friend
                is_openim = uname.endswith("@openim")
                if is_openim and not include_openim:
                    continue
                seen.add(uname)

                lv = parse_lvbuff(lvbuff)
                approx = anchors.approx_ym(c_rid) if (c_rid and (cutoff_rc_rowid is None or c_rid >= cutoff_rc_rowid)) else ""
                rec = DeletedContactRecord(
                    source_seq=f"#{d_rid}",
                    approx_period=approx,
                    username=uname,
                    alias=_clean_cell(alias),
                    remark=_clean_cell(remark),
                    nickname=_clean_cell(nick),
                    contact_type=ctype,
                    gender=lv.gender_label,
                    region=lv.region,
                    phones=",".join(lv.phones),
                    is_openim=is_openim,
                )
                if _matches_contact_filters(rec, lvbuff, keyword=keyword, gender=gender, region=region):
                    records.append(rec)

        # Also include rcontact rows with (type & 1) = 0 and type != 4 not in DeletedConversationInfo
        rc_query = """
            SELECT rowid, username, alias, conRemark, nickname, type, lvbuff
            FROM rcontact
            WHERE (type & 1) = 0 AND type != 4
            ORDER BY rowid DESC
        """
        for c_rid, uname, alias, remark, nick, ctype, lvbuff in conn.execute(rc_query):
            if cutoff_rc_rowid is not None and c_rid < cutoff_rc_rowid:
                continue
            if not uname or uname in seen or _is_non_personal_account(uname):
                continue
            is_openim = uname.endswith("@openim")
            if is_openim and not include_openim:
                continue
            seen.add(uname)

            lv = parse_lvbuff(lvbuff)
            rec = DeletedContactRecord(
                source_seq=f"rc:{c_rid}",
                approx_period=anchors.approx_ym(c_rid),
                username=uname,
                alias=_clean_cell(alias),
                remark=_clean_cell(remark),
                nickname=_clean_cell(nick),
                contact_type=ctype,
                gender=lv.gender_label,
                region=lv.region,
                phones=",".join(lv.phones),
                is_openim=is_openim,
            )
            if _matches_contact_filters(rec, lvbuff, keyword=keyword, gender=gender, region=region):
                records.append(rec)

        return records[:limit] if limit is not None else records
    finally:
        conn.close()


def _matches_contact_filters(
    rec: DeletedContactRecord,
    lvbuff: bytes | None,
    keyword: str | None,
    gender: str | None,
    region: str | None,
) -> bool:
    if gender and rec.gender != gender:
        return False
    if region:
        rl = region.lower()
        hay_r = f"{rec.region} {rec.remark} {rec.nickname}".lower()
        if rl not in hay_r:
            return False
    if keyword:
        kl = keyword.lower()
        hay = f"{rec.username} {rec.alias} {rec.remark} {rec.nickname} {rec.phones}".lower()
        in_lv = bool(lvbuff and keyword.encode("utf-8") in lvbuff)
        if kl not in hay and not in_lv:
            return False
    return True


def query_recent_added_friends(db_path: str | Path, limit: int = 50) -> list[AddedFriendRecord]:
    """List recently added friends using WeChat system messages (message.type = 10000)."""
    conn = _open_readonly(db_path)
    try:
        if not _table_exists(conn, "message"):
            return []
        rows = conn.execute(
            """
            SELECT m.createTime, m.talker, c.alias, c.conRemark, c.nickname, c.type
            FROM message m
            LEFT JOIN rcontact c ON c.username = m.talker
            WHERE m.type = 10000
              AND (m.content LIKE '%你已添加了%'
                   OR m.content LIKE '%通过了你的朋友验证%'
                   OR m.content LIKE '%现在可以开始聊天了%')
              AND m.talker NOT LIKE '%@chatroom'
            ORDER BY m.createTime DESC
            """
        ).fetchall()
        out: list[AddedFriendRecord] = []
        seen: set[str] = set()
        for ct, talker, alias, remark, nick, ctype in rows:
            if not talker or talker in seen:
                continue
            seen.add(talker)
            dt_str = (
                datetime.datetime.fromtimestamp(ct / 1000.0).strftime("%Y-%m-%d %H:%M")
                if ct
                else ""
            )
            out.append(
                AddedFriendRecord(
                    added_at=dt_str,
                    timestamp_ms=int(ct or 0),
                    username=talker,
                    alias=_clean_cell(alias),
                    remark=_clean_cell(remark),
                    nickname=_clean_cell(nick),
                    still_friend=bool((ctype or 0) & 1),
                )
            )
            if len(out) >= limit:
                break
        return out
    finally:
        conn.close()


def search_sns_moments(
    sns_db_path: str | Path,
    keywords: Sequence[str],
    main_db_path: str | Path | None = None,
    gender: str | None = None,
    deleted_only: bool = False,
    limit: int = 100,
) -> list[MomentsMatch]:
    """Search unencrypted SnsMicroMsg.db SnsInfo posts for keywords and cross-reference rcontact."""
    clean_kws = [k.strip() for k in keywords if k.strip()]
    if not clean_kws:
        raise ValueError("At least one non-empty keyword is required for Moments search.")
    kw_bytes = [(k, k.encode("utf-8")) for k in clean_kws]

    sconn = _open_readonly(sns_db_path)
    mconn = _open_readonly(main_db_path) if main_db_path else None
    try:
        by_user: dict[str, dict] = {}
        for uname, ct, content in sconn.execute(
            "SELECT userName, createTime, content FROM SnsInfo WHERE content IS NOT NULL"
        ):
            if not uname:
                continue
            raw = content if isinstance(content, bytes) else str(content).encode("utf-8", "ignore")
            matched = [k for k, kb in kw_bytes if kb in raw]
            if not matched:
                continue
            readable = " ".join(
                re.findall(r"[\u4e00-\u9fffA-Za-z0-9_]{2,}", raw.decode("utf-8", errors="ignore"))[:20]
            )
            dt_str = datetime.datetime.fromtimestamp(int(ct)).strftime("%Y-%m-%d") if ct else ""
            entry = by_user.setdefault(uname, {"kws": set(), "posts": []})
            entry["kws"].update(matched)
            entry["posts"].append((int(ct or 0), dt_str, readable[:100]))

        results: list[MomentsMatch] = []
        for uname, info in by_user.items():
            alias = remark = nick = region = ""
            status = "未知"
            gender_label = "未知"
            if mconn is not None and _table_exists(mconn, "rcontact"):
                row = mconn.execute(
                    "SELECT alias, conRemark, nickname, type, lvbuff FROM rcontact WHERE username=?",
                    (uname,),
                ).fetchone()
                if row:
                    al, rm, nk, tp, lv = row
                    alias = _clean_cell(al)
                    remark = _clean_cell(rm)
                    nick = _clean_cell(nk)
                    status = "好友" if ((tp or 0) & 1) else "已删/非好友"
                    lv_info = parse_lvbuff(lv)
                    gender_label = lv_info.gender_label
                    region = lv_info.region

            if deleted_only and status == "好友":
                continue
            if gender and gender_label != gender:
                continue

            posts_sorted = sorted(info["posts"], key=lambda x: x[0], reverse=True)
            samples = tuple((d, txt) for _, d, txt in posts_sorted[:3])
            results.append(
                MomentsMatch(
                    username=uname,
                    alias=alias,
                    remark=remark,
                    nickname=nick,
                    status=status,
                    gender=gender_label,
                    region=region,
                    matched_keywords=tuple(sorted(info["kws"])),
                    post_count=len(posts_sorted),
                    samples=samples,
                )
            )

        results.sort(key=lambda m: (len(m.matched_keywords), m.post_count), reverse=True)
        return results[:limit]
    finally:
        sconn.close()
        if mconn is not None:
            mconn.close()


def scan_raw_deleted_fragments(
    decrypted_db_path: str | Path,
    keyword: str,
    max_hits: int = 50,
    chunk_size: int = 8 * 1024 * 1024,
) -> list[RawFragmentHit]:
    """Stream-scan decrypted SQLite bytes (including freelist/unallocated pages) for UTF-8 keyword."""
    needle = keyword.encode("utf-8")
    wxid_re = re.compile(rb"wxid_[A-Za-z0-9_-]{6,32}")
    hits: list[RawFragmentHit] = []
    seen_ctx: set[str] = set()

    with Path(decrypted_db_path).open("rb") as f:
        offset = 0
        tail = b""
        while len(hits) < max_hits:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            buf = tail + chunk
            start = 0
            while len(hits) < max_hits:
                idx = buf.find(needle, start)
                if idx == -1:
                    break
                abs_pos = offset - len(tail) + idx
                ctx = buf[max(0, idx - 180) : min(len(buf), idx + 180)]
                wxs = tuple(sorted({m.decode("ascii", "ignore") for m in wxid_re.findall(ctx)}))
                readable = " ".join(
                    re.findall(r"[\u4e00-\u9fffA-Za-z0-9_@.-]{2,}", ctx.decode("utf-8", "ignore"))[:20]
                )
                sig = f"{wxs}|{readable[:60]}"
                if sig not in seen_ctx:
                    seen_ctx.add(sig)
                    hits.append(
                        RawFragmentHit(
                            offset_hex=hex(abs_pos),
                            keyword=keyword,
                            nearby_wxids=wxs,
                            context=readable[:160],
                        )
                    )
                start = idx + len(needle)
            tail = buf[-320:]
            offset += len(chunk)
    return hits


# ---------------------------------------------------------------------------
# CSV & Markdown Exporters
# ---------------------------------------------------------------------------

def export_deleted_friends_csv(records: Iterable[DeletedContactRecord], out_path: str | Path) -> Path:
    """Export deleted friend records to UTF-8-SIG CSV (Excel-friendly)."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "序号/位置", "约时段", "备注", "微信号", "昵称", "性别", "地区", "手机号线索", "原始ID", "是否企微"
        ])
        for r in records:
            writer.writerow([
                r.source_seq, r.approx_period, r.remark, r.alias, r.nickname,
                r.gender, r.region, r.phones, r.username, "是" if r.is_openim else "否",
            ])
    return out_path


def export_deleted_friends_markdown(
    records: Sequence[DeletedContactRecord],
    out_path: str | Path,
    title: str = "已删除微信好友检索清单",
) -> Path:
    """Export deleted friend records to a clean Markdown table."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# {title}\n",
        f"- 命中总计：**{len(records)}** 条\n",
        "| 位置 | 约时段 | 备注 | 微信号 | 昵称 | 性别 | 地区 | 手机号线索 | 原始ID |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in records:
        wx = f"`{r.alias}`" if r.alias else ""
        lines.append(
            f"| {r.source_seq} | {r.approx_period} | {r.remark} | {wx} | {r.nickname} | "
            f"{r.gender} | {r.region} | {r.phones} | `{r.username}` |"
        )
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def export_moments_csv(matches: Iterable[MomentsMatch], out_path: str | Path) -> Path:
    """Export SnsMicroMsg Moments matches to UTF-8-SIG CSV."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "命中词", "命中条数", "状态", "性别", "地区", "备注", "微信号", "昵称", "原始ID", "示例内容"
        ])
        for m in matches:
            sample_str = " ; ".join(f"[{d}] {s}" for d, s in m.samples)
            writer.writerow([
                ",".join(m.matched_keywords), m.post_count, m.status, m.gender, m.region,
                m.remark, m.alias, m.nickname, m.username, sample_str,
            ])
    return out_path


def export_moments_markdown(
    matches: Sequence[MomentsMatch],
    out_path: str | Path,
    title: str = "朋友圈关键词交叉检索结果",
) -> Path:
    """Export SnsMicroMsg Moments matches to Markdown."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# {title}\n",
        f"- 命中用户：**{len(matches)}** 人\n",
        "| 命中词 | 条数 | 状态 | 性别 | 地区 | 备注 | 微信号 | 昵称 | 示例片段 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for m in matches:
        wx = f"`{m.alias}`" if m.alias else ""
        sample = _clean_cell(f"[{m.samples[0][0]}] {m.samples[0][1]}") if m.samples else ""
        lines.append(
            f"| {', '.join(m.matched_keywords)} | {m.post_count} | {m.status} | {m.gender} | "
            f"{m.region} | {m.remark} | {wx} | {m.nickname} | {sample} |"
        )
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path
