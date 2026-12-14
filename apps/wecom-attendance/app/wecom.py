"""企业微信打卡数据客户端与 SQLite 存储。

接口要点（实测）：
  - gettoken                获取 access_token（不受可信 IP 限制）
  - department/list         部门列表
  - user/list               成员列表（department_id + fetch_child=1）
  - checkin/getcheckindata  打卡明细，时间参数为秒，单次跨度 <= 30 天、<= 100 人
                            响应字段是 checkindata（不是 data）
  - 60020 表示出口 IP 不在可信 IP 列表，属于可重试错误
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_URL = "https://qyapi.weixin.qq.com/cgi-bin"
TZ = ZoneInfo("Asia/Shanghai")
MAX_SPAN = 30 * 86400
MAX_USERS = 100

DB_PATH = Path(os.environ.get("WECOM_DB_PATH", Path(__file__).resolve().parent.parent / "data" / "attendance.db"))
CORP_ID = os.environ.get("WECOM_CORP_ID", "")
CORP_SECRET = os.environ.get("WECOM_CORP_SECRET", "")
API_TOKEN = os.environ.get("WECOM_API_TOKEN", "")
BACKFILL_DAYS = int(os.environ.get("WECOM_BACKFILL_DAYS", "30"))

_lock = threading.Lock()


# ---------------------------------------------------------------- DB

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    userid TEXT PRIMARY KEY,
    name TEXT,
    departments TEXT,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS attendance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    userid TEXT NOT NULL,
    name TEXT,
    departments TEXT,
    groupid INTEGER,
    groupname TEXT,
    checkin_time INTEGER NOT NULL,
    checkin_type TEXT,
    exception_type TEXT,
    location_title TEXT,
    location_detail TEXT,
    wifiname TEXT,
    deviceid TEXT,
    sch_checkin_time INTEGER,
    timeline_id INTEGER,
    notes TEXT,
    synced_at INTEGER NOT NULL,
    UNIQUE(userid, checkin_time, checkin_type, groupid)
);
CREATE INDEX IF NOT EXISTS idx_att_time ON attendance(checkin_time);
CREATE INDEX IF NOT EXISTS idx_att_user ON attendance(userid, checkin_time);
CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at INTEGER NOT NULL,
    finished_at INTEGER,
    start_date TEXT,
    end_date TEXT,
    fetched INTEGER DEFAULT 0,
    inserted INTEGER DEFAULT 0,
    status TEXT,
    message TEXT
);
CREATE TABLE IF NOT EXISTS leaves (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sp_number TEXT,
    userid TEXT NOT NULL,
    name TEXT,
    departments TEXT,
    date TEXT NOT NULL,
    leave_type TEXT,
    title TEXT,
    description TEXT,
    duration_value REAL,
    duration_unit TEXT,
    start_text TEXT,
    end_text TEXT,
    synced_at INTEGER NOT NULL,
    UNIQUE(sp_number, userid, date)
);
CREATE INDEX IF NOT EXISTS idx_leave_date ON leaves(date);
CREATE INDEX IF NOT EXISTS idx_leave_user ON leaves(userid, date);
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


def get_state(key: str) -> str | None:
    with connect() as conn:
        row = conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_state(key: str, value: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO state(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


# ---------------------------------------------------------------- WeCom client


class WeComError(RuntimeError):
    def __init__(self, errcode: int, errmsg: str):
        super().__init__(f"[{errcode}] {errmsg}")
        self.errcode = errcode
        self.errmsg = errmsg


class WeComClient:
    def __init__(self, corpid: str, secret: str):
        if not corpid or not secret:
            raise WeComError(-1, "缺少 WECOM_CORP_ID / WECOM_CORP_SECRET")
        self.corpid = corpid
        self.secret = secret
        self._token: str | None = None
        self._token_expire = 0.0

    def token(self, force: bool = False) -> str:
        if not force and self._token and time.time() < self._token_expire:
            return self._token
        q = urllib.parse.urlencode({"corpid": self.corpid, "corpsecret": self.secret})
        data = self._get(f"{BASE_URL}/gettoken?{q}")
        if data.get("errcode") != 0:
            raise WeComError(data.get("errcode", -1), data.get("errmsg", "gettoken failed"))
        self._token = data["access_token"]
        self._token_expire = time.time() + int(data.get("expires_in", 7200)) - 300
        return self._token

    def _get(self, url: str) -> dict:
        with urllib.request.urlopen(url, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _post(self, path: str, body: dict, retries: int = 8) -> dict:
        last: dict = {}
        for attempt in range(retries):
            token = self.token(force=attempt > 0 and last.get("errcode") in (40014, 42001))
            url = f"{BASE_URL}/{path}?access_token={token}"
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    last = json.loads(resp.read().decode("utf-8"))
            except Exception as exc:  # 网络抖动也重试
                last = {"errcode": -1, "errmsg": str(exc)}
            code = last.get("errcode")
            if code == 0:
                return last
            # 60020 出口 IP 未加白、45009/45033 频率限制：可重试
            if code in (60020, 45009, 45033, -1):
                time.sleep(min(2 + attempt * 1.5, 10))
                continue
            raise WeComError(code, last.get("errmsg", ""))
        raise WeComError(last.get("errcode", -1), last.get("errmsg", "retry exhausted"))

    def _get_api(self, path: str, params: dict | None = None, retries: int = 8) -> dict:
        last: dict = {}
        for attempt in range(retries):
            token = self.token(force=attempt > 0 and last.get("errcode") in (40014, 42001))
            q = dict(params or {})
            q["access_token"] = token
            url = f"{BASE_URL}/{path}?{urllib.parse.urlencode(q)}"
            try:
                last = self._get(url)
            except Exception as exc:
                last = {"errcode": -1, "errmsg": str(exc)}
            code = last.get("errcode")
            if code == 0:
                return last
            if code in (60020, 45009, 45033, -1):
                time.sleep(min(2 + attempt * 1.5, 10))
                continue
            raise WeComError(code, last.get("errmsg", ""))
        raise WeComError(last.get("errcode", -1), last.get("errmsg", "retry exhausted"))

    # ---- 业务接口

    def departments(self) -> list[dict]:
        return self._get_api("department/list").get("department", [])

    def users(self) -> list[dict]:
        dept_names = {d["id"]: d.get("name", "") for d in self.departments()}
        result: dict[str, dict] = {}
        for dept_id in dept_names:
            data = self._get_api("user/list", {"department_id": dept_id, "fetch_child": 1})
            for u in data.get("userlist", []):
                depts = [dept_names.get(d, str(d)) for d in u.get("department", [])]
                result[u["userid"]] = {
                    "userid": u["userid"],
                    "name": u.get("name", ""),
                    "departments": "/".join(depts),
                }
        return list(result.values())

    def checkin_records(self, userids: list[str], start: int, end: int) -> list[dict]:
        data = self._post(
            "checkin/getcheckindata",
            {
                "useridlist": userids,
                "starttime": int(start),
                "endtime": int(end),
                "opencheckindatatype": 3,
            },
        )
        return data.get("checkindata", []) or []

    def checkin_daydata(self, userids: list[str], start: int, end: int) -> list[dict]:
        """打卡日报，含与考勤联动的请假/外出审批（holiday_infos）。"""
        data = self._post(
            "checkin/getcheckin_daydata",
            {
                "starttime": int(start),
                "endtime": int(end),
                "useridlist": userids,
            },
        )
        return data.get("datas", []) or []


# ---------------------------------------------------------------- sync


def _fmt(ts: int) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M:%S")


def sync(days: int | None = None, full: bool = False) -> dict:
    """增量同步打卡数据。

    days 指定回溯天数；默认从上次成功同步时间往前重叠 2 天。
    full=True 时按 BACKFILL_DAYS 重新拉取（仍然是增量写入，不会重复）。
    """
    init_db()
    client = WeComClient(CORP_ID, CORP_SECRET)
    now = int(time.time())

    if full or days is not None:
        start = now - int((days if days is not None else BACKFILL_DAYS) * 86400)
    else:
        last = get_state("last_success_end")
        start = int(last) - 2 * 86400 if last else now - BACKFILL_DAYS * 86400

    start = max(start, now - 366 * 86400)
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO sync_runs(started_at, start_date, end_date, status) VALUES(?,?,?,?)",
            (now, _fmt(start), _fmt(now), "running"),
        )
        run_id = cur.lastrowid

    fetched = inserted = 0
    leaves_fetched = leaves_inserted = 0
    try:
        users = client.users()
        with connect() as conn:
            for u in users:
                conn.execute(
                    "INSERT INTO users(userid, name, departments, updated_at) VALUES(?,?,?,?) "
                    "ON CONFLICT(userid) DO UPDATE SET name=excluded.name, "
                    "departments=excluded.departments, updated_at=excluded.updated_at",
                    (u["userid"], u["name"], u["departments"], now),
                )
        user_map = {u["userid"]: u for u in users}
        userids = list(user_map)

        chunk_start = start
        while chunk_start <= now:
            chunk_end = min(chunk_start + MAX_SPAN - 1, now)
            for i in range(0, len(userids), MAX_USERS):
                batch = userids[i : i + MAX_USERS]
                records = client.checkin_records(batch, chunk_start, chunk_end)
                fetched += len(records)
                inserted += _store_records(records, user_map, now)

                daydata = client.checkin_daydata(batch, chunk_start, chunk_end)
                n_leave, n_leave_new = _store_leaves(daydata, user_map, now)
                leaves_fetched += n_leave
                leaves_inserted += n_leave_new
            chunk_start = chunk_end + 1

        with connect() as conn:
            conn.execute(
                "UPDATE sync_runs SET finished_at=?, fetched=?, inserted=?, status=?, message=? WHERE id=?",
                (int(time.time()), fetched, inserted, "success",
                 f"users={len(userids)} leaves={leaves_fetched}/{leaves_inserted}", run_id),
            )
        set_state("last_success_end", str(now))
        set_state("last_success_at", _fmt(now))
        return {
            "status": "success",
            "users": len(userids),
            "from": _fmt(start),
            "to": _fmt(now),
            "fetched": fetched,
            "inserted": inserted,
            "leaves_fetched": leaves_fetched,
            "leaves_inserted": leaves_inserted,
        }
    except Exception as exc:
        with connect() as conn:
            conn.execute(
                "UPDATE sync_runs SET finished_at=?, fetched=?, inserted=?, status=?, message=? WHERE id=?",
                (int(time.time()), fetched, inserted, "failed", str(exc)[:500], run_id),
            )
        raise


def _store_records(records: list[dict], user_map: dict[str, dict], now: int) -> int:
    if not records:
        return 0
    rows = []
    for r in records:
        uid = r.get("userid", "")
        u = user_map.get(uid, {})
        rows.append(
            (
                uid,
                u.get("name", ""),
                u.get("departments", ""),
                r.get("groupid"),
                r.get("groupname"),
                r.get("checkin_time"),
                r.get("checkin_type"),
                r.get("exception_type"),
                r.get("location_title"),
                r.get("location_detail"),
                r.get("wifiname"),
                r.get("deviceid"),
                r.get("sch_checkin_time"),
                r.get("timeline_id"),
                r.get("notes"),
                now,
            )
        )
    with _lock, connect() as conn:
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO attendance("
            "userid, name, departments, groupid, groupname, checkin_time, checkin_type, "
            "exception_type, location_title, location_detail, wifiname, deviceid, "
            "sch_checkin_time, timeline_id, notes, synced_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        return conn.total_changes - before


LEAVE_TYPES = ("事假", "病假", "年假", "调休", "婚假", "产假", "陪产假", "丧假", "哺乳假", "审批打卡")


def _text_of(field: dict | None) -> str:
    if not field:
        return ""
    return "".join(t.get("text", "") for t in field.get("data", []) or [])


def _parse_leave(title: str) -> tuple[str, float | None, str | None]:
    """从“病假2.4小时”这类标题中解析类型与时长。"""
    leave_type = "其他"
    for t in LEAVE_TYPES:
        if t in title:
            leave_type = t
            break
    m = re.search(r"(\d+(?:\.\d+)?)\s*(小时|天|分钟)", title)
    if not m:
        return leave_type, None, None
    value = float(m.group(1))
    unit = m.group(2)
    if unit == "分钟":
        value = round(value / 60, 3)
        unit = "小时"
    return leave_type, value, unit


def _parse_range(desc: str) -> tuple[str | None, str | None]:
    m = re.match(r"(.+?)\s*-\s*(.+)", desc.strip())
    return (m.group(1).strip(), m.group(2).strip()) if m else (None, None)


def _store_leaves(datas: list[dict], user_map: dict[str, dict], now: int) -> tuple[int, int]:
    """写入打卡日报中与考勤联动的请假/外出审批，按 (审批单号, 人, 日期) 去重。"""
    rows = []
    for item in datas:
        holidays = item.get("holiday_infos") or []
        if not holidays:
            continue
        base = item.get("base_info", {}) or {}
        uid = base.get("acctid") or base.get("userid") or ""
        raw_date = base.get("date")
        if isinstance(raw_date, (int, float)):
            ts = raw_date / 1000 if raw_date > 100_000_000_000 else raw_date
            day = datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d")
        else:
            day = str(raw_date or "")
        u = user_map.get(uid, {})
        for h in holidays:
            title = _text_of(h.get("sp_title"))
            desc = _text_of(h.get("sp_description"))
            leave_type, value, unit = _parse_leave(title)
            start_text, end_text = _parse_range(desc)
            rows.append((
                h.get("sp_number"), uid, u.get("name", ""), u.get("departments", ""),
                day, leave_type, title, desc, value, unit, start_text, end_text, now,
            ))
    if not rows:
        return 0, 0
    with _lock, connect() as conn:
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO leaves(sp_number, userid, name, departments, date, "
            "leave_type, title, description, duration_value, duration_unit, "
            "start_text, end_text, synced_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        return len(rows), conn.total_changes - before


def query_leaves(start: str | None, end: str | None, userids: list[str] | None = None,
                 types: list[str] | None = None, limit: int = 200, offset: int = 0) -> dict:
    now = datetime.now(TZ)
    default_start = (now - timedelta(days=29)).strftime("%Y-%m-%d")

    def to_day(value: str | None, default: str) -> str:
        if not value:
            return default
        value = value.strip()
        if value.isdigit():
            ts = int(value)
            ts = ts / 1000 if ts > 100_000_000_000 else ts
            return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d")
        return value

    start_day = to_day(start, default_start)
    end_day = to_day(end, now.strftime("%Y-%m-%d"))
    where = ["date BETWEEN ? AND ?"]
    params: list = [start_day, end_day]
    if userids:
        where.append(f"userid IN ({','.join('?' * len(userids))})")
        params += userids
    if types:
        where.append(f"leave_type IN ({','.join('?' * len(types))})")
        params += types
    clause = " AND ".join(where)
    with connect() as conn:
        total = conn.execute(f"SELECT COUNT(*) c FROM leaves WHERE {clause}", params).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM leaves WHERE {clause} ORDER BY date, userid LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
    return {
        "range": {"start": start_day, "end": end_day},
        "total": total,
        "count": len(rows),
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(rows) < total,
        "note": "仅包含与考勤联动的请假/外出审批（来源：打卡日报 holiday_infos）",
        "leaves": [dict(r) for r in rows],
    }


def _parse_time(value: str | None, default: int, end_of_day: bool = False) -> int:
    if not value:
        return default
    value = value.strip()
    if value.isdigit():
        return int(value)
    dt = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=TZ)
    ts = int(dt.timestamp())
    return ts + 86399 if end_of_day else ts


def default_start_ts() -> int:
    """默认窗口：含今天在内的最近 30 个自然日（今天 00:00 往前推 29 天）。"""
    today = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    return int((today - timedelta(days=29)).timestamp())


def _decorate(row: dict) -> dict:
    ts = row.get("checkin_time")
    if ts:
        dt = datetime.fromtimestamp(ts, TZ)
        row["date"] = dt.strftime("%Y-%m-%d")
        row["checkin_time_text"] = dt.strftime("%Y-%m-%d %H:%M:%S")
        row["weekday"] = dt.isoweekday()
    row["exception"] = bool(row.get("exception_type"))
    # “未打卡”是企微按排班时间生成的缺卡标记，不是真实打卡动作
    row["is_punch"] = "未打卡" not in (row.get("exception_type") or "")
    return row


def query_records(start: str | None, end: str | None, userids: list[str] | None = None,
                  types: list[str] | None = None, exception: bool | None = None,
                  department: str | None = None, include_missing: bool = False,
                  with_leave: bool = False,
                  limit: int = 200, offset: int = 0, order: str = "asc") -> dict:
    now = int(time.time())
    st = _parse_time(start, default_start_ts())
    en = _parse_time(end, now, end_of_day=True)
    if en < st:
        st, en = en, st

    where = ["checkin_time BETWEEN ? AND ?"]
    params: list = [st, en]
    if userids:
        where.append(f"userid IN ({','.join('?' * len(userids))})")
        params += userids
    if types:
        where.append(f"checkin_type IN ({','.join('?' * len(types))})")
        params += types
    if exception is True:
        where.append("exception_type IS NOT NULL AND exception_type <> ''")
    elif exception is False:
        where.append("(exception_type IS NULL OR exception_type = '')")
    if department:
        where.append("departments LIKE ?")
        params.append(f"%{department}%")
    if not include_missing:
        where.append("exception_type NOT LIKE '%未打卡%'")
    clause = " AND ".join(where)
    order_sql = "DESC" if order.lower() == "desc" else "ASC"

    with connect() as conn:
        total = conn.execute(f"SELECT COUNT(*) c FROM attendance WHERE {clause}", params).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM attendance WHERE {clause} "
            f"ORDER BY checkin_time {order_sql}, id {order_sql} LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()

    records = [_decorate(dict(r)) for r in rows]
    start_day = datetime.fromtimestamp(st, TZ).date()
    end_day = datetime.fromtimestamp(en, TZ).date()
    if with_leave and records:
        leave_map: dict[tuple[str, str], list[dict]] = {}
        uids = sorted({r["userid"] for r in records})
        with connect() as conn:
            lrows = conn.execute(
                "SELECT sp_number, userid, name, date, leave_type, title, "
                "duration_value, duration_unit, start_text, end_text "
                "FROM leaves WHERE date BETWEEN ? AND ? "
                f"AND userid IN ({','.join('?' * len(uids))})",
                [start_day.isoformat(), end_day.isoformat()] + uids,
            ).fetchall()
        for lr in lrows:
            leave_map.setdefault((lr["userid"], lr["date"]), []).append(dict(lr))
        for r in records:
            r["leaves"] = leave_map.get((r["userid"], r.get("date")), [])
            r["on_leave"] = bool(r["leaves"])
    return {
        "range": {
            "start": _fmt(st),
            "end": _fmt(en),
            "days": (end_day - start_day).days + 1,
            "timezone": "Asia/Shanghai",
        },
        "include_missing": include_missing,
        "with_leave": with_leave,
        "total": total,
        "count": len(records),
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(records) < total,
        "records": records,
    }


def summary(start: str | None, end: str | None, department: str | None = None) -> dict:
    now = int(time.time())
    st = _parse_time(start, default_start_ts())
    en = _parse_time(end, now, end_of_day=True)
    where = ["checkin_time BETWEEN ? AND ?"]
    params: list = [st, en]
    if department:
        where.append("departments LIKE ?")
        params.append(f"%{department}%")
    clause = " AND ".join(where)
    with connect() as conn:
        rows = conn.execute(
            "SELECT userid, name, departments, "
            "SUM(CASE WHEN exception_type LIKE '%未打卡%' THEN 1 ELSE 0 END) missing, "
            "SUM(CASE WHEN exception_type NOT LIKE '%未打卡%' THEN 1 ELSE 0 END) punches, "
            "COUNT(DISTINCT CASE WHEN exception_type NOT LIKE '%未打卡%' "
            "      THEN date(checkin_time,'unixepoch','+8 hours') END) days, "
            "MIN(CASE WHEN exception_type NOT LIKE '%未打卡%' THEN checkin_time END) first_checkin, "
            "MAX(CASE WHEN exception_type NOT LIKE '%未打卡%' THEN checkin_time END) last_checkin, "
            "SUM(CASE WHEN exception_type NOT LIKE '%未打卡%' AND exception_type <> '' "
            "    THEN 1 ELSE 0 END) exceptions "
            f"FROM attendance WHERE {clause} "
            "GROUP BY userid ORDER BY punches DESC",
            params,
        ).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["first_checkin"] = _fmt(d["first_checkin"]) if d["first_checkin"] else None
        d["last_checkin"] = _fmt(d["last_checkin"]) if d["last_checkin"] else None
        items.append(d)

    # 请假情况：按人统计请假条数，以及“缺卡标记落在请假日期上”的数量
    s_day = datetime.fromtimestamp(st, TZ).date().isoformat()
    e_day = datetime.fromtimestamp(en, TZ).date().isoformat()
    leave_cnt: dict[str, int] = {}
    missing_on_leave: dict[str, int] = {}
    with connect() as conn:
        for r in conn.execute(
            "SELECT userid, COUNT(*) c FROM leaves WHERE date BETWEEN ? AND ? GROUP BY userid",
            (s_day, e_day),
        ).fetchall():
            leave_cnt[r["userid"]] = r["c"]
        for r in conn.execute(
            "SELECT a.userid, COUNT(DISTINCT a.id) c FROM attendance a "
            "JOIN leaves l ON a.userid=l.userid "
            "AND date(a.checkin_time,'unixepoch','+8 hours')=l.date "
            "WHERE a.checkin_time BETWEEN ? AND ? AND a.exception_type LIKE '%未打卡%' "
            "GROUP BY a.userid",
            (st, en),
        ).fetchall():
            missing_on_leave[r["userid"]] = r["c"]
    for d in items:
        d["leaves"] = leave_cnt.get(d["userid"], 0)
        d["missing_on_leave"] = missing_on_leave.get(d["userid"], 0)
        d["missing_unexplained"] = max(0, d["missing"] - d["missing_on_leave"])

    return {
        "range": {"start": _fmt(st), "end": _fmt(en), "timezone": "Asia/Shanghai"},
        "count": len(items),
        "punches": sum(d["punches"] for d in items),
        "missing": sum(d["missing"] for d in items),
        "leaves": sum(d["leaves"] for d in items),
        "missing_on_leave": sum(d["missing_on_leave"] for d in items),
        "missing_unexplained": sum(d["missing_unexplained"] for d in items),
        "note": (
            "punches 仅统计真实打卡；missing 为企微缺卡标记；"
            "missing_on_leave 指缺卡标记落在有请假记录的日期上（按日期匹配，非精确时段覆盖）"
        ),
        "users": items,
    }


def daily_stats(start: str | None, end: str | None, department: str | None = None) -> dict:
    now = int(time.time())
    st = _parse_time(start, default_start_ts())
    en = _parse_time(end, now, end_of_day=True)
    where = ["checkin_time BETWEEN ? AND ?"]
    params: list = [st, en]
    if department:
        where.append("departments LIKE ?")
        params.append(f"%{department}%")
    clause = " AND ".join(where)
    with connect() as conn:
        rows = conn.execute(
            "SELECT date(checkin_time,'unixepoch','+8 hours') date, "
            "SUM(CASE WHEN exception_type NOT LIKE '%未打卡%' THEN 1 ELSE 0 END) punches, "
            "SUM(CASE WHEN exception_type LIKE '%未打卡%' THEN 1 ELSE 0 END) missing, "
            "COUNT(DISTINCT CASE WHEN exception_type NOT LIKE '%未打卡%' THEN userid END) users, "
            "SUM(CASE WHEN exception_type NOT LIKE '%未打卡%' AND exception_type <> '' "
            "    THEN 1 ELSE 0 END) exceptions, "
            "SUM(CASE WHEN checkin_type='上班打卡' AND exception_type NOT LIKE '%未打卡%' "
            "    THEN 1 ELSE 0 END) checkin_in, "
            "SUM(CASE WHEN checkin_type='下班打卡' AND exception_type NOT LIKE '%未打卡%' "
            "    THEN 1 ELSE 0 END) checkin_out "
            f"FROM attendance WHERE {clause} GROUP BY date ORDER BY date",
            params,
        ).fetchall()
    daily = [dict(r) for r in rows]
    s_day = datetime.fromtimestamp(st, TZ).date().isoformat()
    e_day = datetime.fromtimestamp(en, TZ).date().isoformat()
    with connect() as conn:
        leave_by_day = {r["date"]: r["c"] for r in conn.execute(
            "SELECT date, COUNT(*) c FROM leaves WHERE date BETWEEN ? AND ? GROUP BY date",
            (s_day, e_day),
        ).fetchall()}
    for d in daily:
        d["leaves"] = leave_by_day.get(d["date"], 0)
    return {
        "range": {"start": _fmt(st), "end": _fmt(en), "timezone": "Asia/Shanghai"},
        "count": len(daily),
        "punches": sum(d["punches"] for d in daily),
        "missing": sum(d["missing"] for d in daily),
        "leaves": sum(d["leaves"] for d in daily),
        "daily": daily,
    }


def sync_status(limit: int = 10) -> dict:
    with connect() as conn:
        runs = [dict(r) for r in conn.execute(
            "SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]
        total = conn.execute("SELECT COUNT(*) c FROM attendance").fetchone()["c"]
        users = conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
        leaves = conn.execute("SELECT COUNT(*) c FROM leaves").fetchone()["c"]
        first = conn.execute("SELECT MIN(checkin_time) t FROM attendance").fetchone()["t"]
        last = conn.execute("SELECT MAX(checkin_time) t FROM attendance").fetchone()["t"]
    for r in runs:
        for k in ("started_at", "finished_at"):
            if r.get(k):
                r[k + "_text"] = _fmt(r[k])
    return {
        "records": total,
        "users": users,
        "leaves": leaves,
        "first_record": _fmt(first) if first else None,
        "last_record": _fmt(last) if last else None,
        "last_success_at": get_state("last_success_at"),
        "runs": runs,
    }
