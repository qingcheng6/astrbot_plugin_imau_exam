"""One private SQLite database for the standalone plugin."""

import json
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime

from .changes import detect
from .layout import when_fields
from .manager import BindingStore
from .official_qr import AuthFlowError
from .queries import SHANGHAI


HOURS = (1, 3, 6, 12, 24)
DEFAULT = {"hours": 3, "enabled": True, "notify_changes": True, "notify_auth": True,
           "owner_uid": "", "platform_id": "", "notify_session": ""}
FIELDS = ("id", "course_name", "course_code", "exam_date", "start_time", "end_time", "display_time", "location")


def iso(stamp=None):
    return datetime.fromtimestamp(time.time() if stamp is None else stamp, SHANGHAI).isoformat(timespec="seconds")


def decode(value, default=None):
    return json.loads(value) if value is not None else default


def public_exam(row):
    return {key: row[key] for key in FIELDS if key in row}


def public_event(event):
    result = {**event}
    result.pop("wid", None)
    for key in ("before", "after", "exam"):
        if isinstance(result.get(key), dict):
            result[key] = public_exam(result[key])
    return result


class Store(BindingStore):
    @contextmanager
    def db(self):
        with closing(super().connection()) as db:
            db.execute("PRAGMA secure_delete=ON")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS exams (
                    year TEXT, term TEXT, wid TEXT, presence TEXT, data TEXT, PRIMARY KEY(year,term,wid)
                );
                CREATE TABLE IF NOT EXISTS terms (year TEXT, term TEXT, PRIMARY KEY(year,term));
                CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY, at TEXT NOT NULL, result TEXT NOT NULL, count INTEGER, error TEXT
                );
                CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY, id TEXT UNIQUE, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS outbox (
                    id TEXT PRIMARY KEY, data TEXT NOT NULL, tries INTEGER DEFAULT 0, due REAL NOT NULL,
                    delivered TEXT, kind TEXT NOT NULL
                );
            """)
            with db:
                yield db

    @staticmethod
    def get(db, key, default=None):
        row = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return decode(row[0], default) if row else default

    @staticmethod
    def put(db, key, value):
        db.execute("INSERT INTO state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, json.dumps(value, ensure_ascii=False)))

    def _settings(self, db):
        return {**DEFAULT, **self.get(db, "settings", {})}

    def settings(self):
        with self.db() as db:
            value = self._settings(db)
            due = self.get(db, "next")
            auth = self.get(db, "auth", "missing")
        value["next_at"] = iso(due) if value["enabled"] and due and auth == "valid" else None
        return value

    def configure(self, patch):
        if not isinstance(patch, dict) or set(patch) - DEFAULT.keys():
            raise ValueError("设置项无效。")
        for key in ("enabled", "notify_changes", "notify_auth"):
            if key in patch and type(patch[key]) is not bool:
                raise ValueError("开关参数无效。")
        if "hours" in patch and (type(patch["hours"]) is not int or patch["hours"] not in HOURS):
            raise ValueError("仅支持 1、3、6、12 或 24 小时。")
        if "notify_session" in patch and not isinstance(patch["notify_session"], str):
            raise ValueError("通知会话参数无效。")
        for key, pattern in (("owner_uid", r"[0-9]{5,20}"), ("platform_id", r"[A-Za-z0-9_.-]{1,64}")):
            if key in patch and (not isinstance(patch[key], str) or patch[key] and not re.fullmatch(pattern, patch[key])):
                raise ValueError("QQ UID 或平台实例 ID 无效。")
        with self.db() as db:
            old = self._settings(db)
            value = {**old, **patch}
            if old["owner_uid"] and old["owner_uid"] != value["owner_uid"] and self.get(db, "identity") is not None:
                raise ValueError("更换 QQ 所有者前，请先清除本地考试数据。")
            session = value["notify_session"]
            expected = f"{value['platform_id']}:FriendMessage:{value['owner_uid']}"
            if session and (not value["platform_id"] or not value["owner_uid"] or session != expected):
                raise ValueError("通知会话必须是所配置 QQ 所有者的私聊会话。")
            self.put(db, "settings", value)
            if (old["enabled"], old["hours"]) != (value["enabled"], value["hours"]):
                self.put(db, "next", time.time() + value["hours"] * 3600 if value["enabled"] else None)
        return self.settings()

    def due(self, *, advance=False):
        with self.db() as db:
            cfg = self._settings(db)
            if not cfg["enabled"] or self.get(db, "auth") != "valid":
                return None
            due = self.get(db, "next")
            if due is None or advance:
                due = time.time() + cfg["hours"] * 3600
                self.put(db, "next", due)
            return due

    def credentials(self):
        with self.db() as db:
            row = db.execute("SELECT session FROM binding WHERE id=1").fetchone()
            return decode(row[0]) if row and self.get(db, "auth") == "valid" else None

    def authentication_info(self):
        with self.db() as db:
            row = db.execute("SELECT session FROM binding WHERE id=1").fetchone()
            session = decode(row[0], {}) if row else {}
            return {"established_at": session.get("captured_at"),
                    "last_verified_at": self.get(db, "auth_verified", self.get(db, "last_success")) if session else None}

    def record_auth_validation(self, state):
        with self.db() as db:
            row = db.execute("SELECT session FROM binding WHERE id=1").fetchone()
            if not row or decode(row[0]) != state or self.get(db, "auth") != "valid":
                return False
            self.put(db, "auth_verified", iso())
            return True

    def _queue(self, db, event, delay=0):
        group = "auth" if event["type"].startswith("auth_") else "changes"
        if self._settings(db)["notify_" + group]:
            db.execute("INSERT OR IGNORE INTO outbox(id,data,due,kind) VALUES (?,?,?,?)",
                       (event["event_id"], json.dumps(event, ensure_ascii=False), time.time() + delay, group))

    def _write(self, db, term, rows, *, hold=0):
        at = iso()
        cursor = db.execute("INSERT INTO history(at,result,count) VALUES (?,'success',?)", (at, len(rows)))
        baseline = db.execute("INSERT OR IGNORE INTO terms VALUES (?,?)", term).rowcount == 1
        previous = {wid: {"presence": presence, "record": decode(data)}
                    for wid, presence, data in db.execute("SELECT wid,presence,data FROM exams WHERE year=? AND term=?", term)}
        _, changes = detect(term, previous, rows, baseline=baseline, sync_id=cursor.lastrowid, discovered_at=at)
        for wid in previous.keys() - rows.keys():
            db.execute("UPDATE exams SET presence='pending_confirmation' WHERE year=? AND term=? AND wid=?", (*term, wid))
        for wid, row in rows.items():
            db.execute("""INSERT INTO exams VALUES (?,?,?,'present',?) ON CONFLICT(year,term,wid)
                          DO UPDATE SET presence='present',data=excluded.data""", (*term, wid, json.dumps(row, ensure_ascii=False)))
        for event in changes:
            item = public_event(event)
            db.execute("INSERT OR IGNORE INTO events(id,data) VALUES (?,?)", (item["event_id"], json.dumps(item, ensure_ascii=False)))
            self._queue(db, item, hold)
        self.put(db, "term", list(term))
        self.put(db, "last_success", at)
        db.execute("DELETE FROM history WHERE id < ?", (cursor.lastrowid - 199,))
        return [public_event(item) for item in changes]

    def save(self, state, term, records):
        identity = state.get("account_fingerprint")
        with self.db() as db:
            old_identity = self.get(db, "identity")
            old_binding = db.execute("SELECT snapshot FROM binding WHERE id=1").fetchone()
            if old_identity is not None or old_binding and old_binding[0]:
                if not identity or old_identity != identity:
                    raise AuthFlowError("无法确认是原教务账号。更换账号前须明确清除旧数据。")
            if old_identity is None:
                self.put(db, "identity", identity or "unverified")
            if self.get(db, "auth") == "manual_required":
                self._queue(db, {"type": "auth_recovered", "event_id": uuid.uuid4().hex})
            self.put(db, "auth", "valid")
            self.put(db, "auth_verified", iso())
            db.execute("""INSERT INTO binding(id,session,snapshot) VALUES (1,?,NULL) ON CONFLICT(id)
                          DO UPDATE SET session=excluded.session,snapshot=NULL""", (json.dumps(state),))
            self._write(db, term, records)
            cfg = self._settings(db)
            self.put(db, "next", time.time() + cfg["hours"] * 3600 if cfg["enabled"] else None)

    def sync_done(self, session, *, term=None, rows=None, error=None, expired=False, hold=0):
        with self.db() as db:
            existing = db.execute("SELECT session FROM binding WHERE id=1").fetchone()
            persisted = decode(existing[0]) if existing else None
            if not persisted or persisted.get("captured_at") != session.get("captured_at"):
                return None
            if error:
                db.execute("INSERT INTO history(at,result,error) VALUES (?,'failed',?)", (iso(), error))
                if expired and self.get(db, "auth") == "valid":
                    self.put(db, "auth", "manual_required")
                    self._queue(db, {"type": "auth_required", "event_id": uuid.uuid4().hex})
                return []
            if self.get(db, "identity") == "unverified" and session.get("account_fingerprint"):
                self.put(db, "identity", session["account_fingerprint"])
                db.execute("UPDATE binding SET session=? WHERE id=1", (json.dumps(session),))
            self.put(db, "auth_verified", iso())
            return self._write(db, term, rows, hold=hold)

    def logout(self):
        with self.db() as db:
            db.execute("UPDATE binding SET session=NULL WHERE id=1")
            self.put(db, "auth", "missing")
            self.put(db, "next", None)
            db.execute("UPDATE outbox SET delivered='dismissed' WHERE kind='auth' AND delivered IS NULL")

    def clear(self):
        with self.db() as db:
            for table in ("binding", "exams", "terms", "history", "events", "outbox"):
                db.execute(f"DELETE FROM {table}")
            db.execute("DELETE FROM state WHERE key!='settings'")

    def notice_batch(self):
        stamp = time.time()
        with self.db() as db:
            cfg = self._settings(db)
            return [decode(data) for data, in db.execute("""
                SELECT data FROM outbox WHERE delivered IS NULL AND due<=? AND tries<3
                AND ((kind='changes' AND ?) OR (kind='auth' AND ?)) ORDER BY rowid LIMIT 30
                """, (stamp, cfg["notify_changes"], cfg["notify_auth"]))]

    def notice_result(self, ids, success, label="sent"):
        with self.db() as db:
            if success:
                db.executemany("UPDATE outbox SET delivered=? WHERE id=? AND delivered IS NULL", [(label, i) for i in ids])
            else:
                db.executemany("UPDATE outbox SET tries=tries+1,due=? WHERE id=? AND delivered IS NULL",
                               [(time.time() + 60, i) for i in ids])

    def feed(self):
        with self.db() as db:
            term = self.get(db, "term")
            rows = db.execute("SELECT presence,data FROM exams WHERE year=? AND term=? ORDER BY wid", term).fetchall() if term else []
            current = [(presence, decode(data)) for presence, data in rows]
            events = [{"sequence": seq, **decode(data)} for seq, data in db.execute(
                "SELECT seq,data FROM events ORDER BY seq DESC LIMIT 250")][::-1]
            history = [{"at": at, "result": result, "count": count, "error": error} for at, result, count, error in db.execute(
                "SELECT at,result,count,error FROM history ORDER BY id DESC LIMIT 20")]
            failure = db.execute("SELECT at,error FROM history WHERE error IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
            last = self.get(db, "last_success")
            auth = self.get(db, "auth", "missing")
        present = [public_exam(row) for presence, row in current if presence == "present"]
        pending = [public_exam(row) for presence, row in current if presence == "pending_confirmation"]
        upcoming, unknown = [], 0
        today = datetime.now(SHANGHAI)
        for presence, row in current:
            if presence != "present":
                continue
            calendar, start, finish = when_fields(row)
            if row.get("raw", {}).get("KSJSSJ") and row.get("end_time"):
                end = datetime.fromisoformat(row["raw"]["KSJSSJ"]).replace(tzinfo=SHANGHAI)
            else:
                end = datetime.fromisoformat(f"{calendar}T{finish}").replace(tzinfo=SHANGHAI) if calendar and start and finish and finish >= start else None
            if end is None:
                unknown += 1
            elif end > today:
                upcoming.append({**public_exam(row), "filter_end_at": end.isoformat()})
        return {"current_term": dict(zip(("academic_year", "semester"), term)) if term else None,
                "current_exams": present, "upcoming_exams": upcoming, "end_time_unknown_count": unknown,
                "pending_confirmation": pending, "events": events, "event_history_truncated": bool(events and events[0]["sequence"] > 1),
                "auth_status": auth, "last_success_at": last, "current_term_synced_at": last,
                "last_attempt_at": history[0]["at"] if history else None, "last_attempt_result": history[0]["result"] if history else None,
                "last_failure": {"at": failure[0], "summary": failure[1]} if failure else None, "history": history}
