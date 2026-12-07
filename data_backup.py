"""SQLite backup/restore for records and settings, independently of authentication."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path


VERSION = 1
APP_ID = 0x494D4155
TABLES = ("state", "exams", "terms", "history", "events", "outbox")
DATA_KEYS = ("settings", "identity", "term", "last_success", "next")


def _columns(db, table):
    return tuple((row[1], row[2], row[5]) for row in db.execute(f"PRAGMA table_info({table})"))


def _rows(db, table):
    if table == "state":
        return db.execute("SELECT key,value FROM state WHERE key IN (?,?,?,?,?)", DATA_KEYS)
    return db.execute(f"SELECT * FROM {table}")


def _append(destination, source, table):
    marks = ",".join("?" for _ in _columns(destination, table))
    destination.executemany(f"INSERT INTO {table} VALUES ({marks})", _rows(source, table))


def export_data(store, target):
    target = Path(target)
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        with store.db() as source, closing(sqlite3.connect(target)) as backup, backup:
            source.execute("BEGIN")
            backup.execute(f"PRAGMA application_id={APP_ID}")
            backup.execute(f"PRAGMA user_version={VERSION}")
            for table in TABLES:
                schema = source.execute("SELECT sql FROM sqlite_master WHERE name=? AND type='table'", (table,)).fetchone()[0]
                backup.execute(schema)
                _append(backup, source, table)
            if backup.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("考试数据备份完整性检查失败。")
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def restore_data(store, path):
    """Run only with the plugin stopped. Preserve the current session on matching identity."""
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as backup:
        backup.execute("PRAGMA trusted_schema=OFF")
        if (backup.execute("PRAGMA application_id").fetchone() != (APP_ID,)
                or backup.execute("PRAGMA user_version").fetchone() != (VERSION,)
                or backup.execute("PRAGMA integrity_check").fetchall() != [("ok",)]):
            raise ValueError("考试数据备份版本不兼容或完整性检查失败。")
        objects = backup.execute("SELECT name,type FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
        if set(objects) != {(table, "table") for table in TABLES}:
            raise ValueError("考试数据备份结构无效。")
        with store.db() as dest:
            dest.execute("BEGIN IMMEDIATE")
            if any(_columns(backup, name) != _columns(dest, name) for name in TABLES):
                raise ValueError("考试数据备份结构不兼容。")
            identity = store.get(dest, "identity")
            if identity is not None and identity != store.get(backup, "identity"):
                raise ValueError("备份属于其他教务账号。")
            # Never revert an acknowledgement that happened after this backup.
            delivered = dest.execute("SELECT id,delivered FROM outbox WHERE delivered IS NOT NULL").fetchall()
            dest.execute("DELETE FROM state WHERE key IN (?,?,?,?,?)", DATA_KEYS)
            for table in TABLES:
                if table != "state":
                    dest.execute(f"DELETE FROM {table}")
                _append(dest, backup, table)
            dest.executemany("UPDATE outbox SET delivered=?2 WHERE id=?1", delivered)
