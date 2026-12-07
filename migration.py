"""Offline migration from the verified legacy ExamSync deployment."""

import argparse
import asyncio
import getpass
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .auth_backup import application_state, unseal
from .data_backup import export_data, restore_data
from .exam_contract import verify
from .store import FIELDS, Store, public_event


def read_db(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


async def migrate(store, exam_db, control_db, config, auth):
    source = json.loads(auth.read_text(encoding="utf-8-sig")) if isinstance(auth, Path) else auth
    session = application_state(source)
    old_settings = json.loads(config.read_text(encoding="utf-8-sig"))
    with closing(read_db(exam_db)) as exams, closing(read_db(control_db)) as ctl:
        current_row = exams.execute("SELECT value FROM runtime_state WHERE key='current_term'").fetchone()
        legacy_term = tuple(json.loads(current_row[0])) if current_row else None
        anchors = {row[0] for row in exams.execute("SELECT wid FROM exams WHERE year=? AND semester=?", legacy_term or ('', ''))}
        async with asyncio.timeout(30):
            term, rows = await verify(session, require_identity=True)
        if legacy_term != term or not anchors.intersection(rows):
            raise ValueError("无法用旧学期记录确认迁移前后是同一个账号。")
        schedule = json.loads(ctl.execute("SELECT value FROM config WHERE key='schedule'").fetchone()[0])
        owner, platform = old_settings["owner_uid"], old_settings["platform_id"]
        previous = store.settings()
        if previous["owner_uid"] and previous["owner_uid"] != owner:
            raise ValueError("目标目录已配置其他 QQ 所有者。")
        with store.db() as db:
            if (db.execute("SELECT COUNT(*) FROM history").fetchone()[0]
                    or db.execute("SELECT COUNT(*) FROM binding").fetchone()[0]):
                raise ValueError("旧版转换只允许写入空插件数据库。")
            # The temporary target is offline. Keep migrated writes in one transaction.
            for key in ("hours", "enabled"):
                if key not in schedule:
                    raise ValueError("旧采集配置不完整。")
            settings = {**previous, "hours": schedule["hours"], "enabled": schedule["enabled"],
                        "owner_uid": owner, "platform_id": platform,
                        "notify_session": f"{platform}:FriendMessage:{owner}"}
            settings.pop("next_at", None)
            store.put(db, "settings", settings)
            db.executemany("INSERT INTO terms VALUES (?,?)", exams.execute("SELECT year,semester FROM term_snapshots"))
            db.executemany("INSERT INTO exams VALUES (?,?,?,?,?)", exams.execute("SELECT year,semester,wid,presence,payload FROM exams"))
            db.executemany("INSERT INTO history VALUES (?,?,?,?,?)", exams.execute("""
                SELECT id,finished_at,CASE WHEN result='success' THEN 'success' ELSE 'failed' END,received_count,
                    CASE WHEN result='success' THEN NULL ELSE '旧版同步未成功。' END FROM sync_history
            """))
            for seq, event_id, payload in exams.execute("SELECT seq,event_id,payload FROM exam_events"):
                item = public_event(json.loads(payload))
                if "fields" in item:
                    item["fields"] = {key: v for key, v in item["fields"].items() if key in FIELDS}
                    if not item["fields"]:
                        continue
                db.execute("INSERT INTO events VALUES (?,?,?)", (seq, event_id, json.dumps(item, ensure_ascii=False)))
            for event_id, payload, due, tries, delivered in ctl.execute("SELECT id,payload,available,tries,delivered FROM outbox"):
                item = json.loads(payload)
                if item.get("test") and delivered is None:
                    continue
                item["event_id"] = event_id
                kind = "auth" if item["type"].startswith("auth_") else "changes"
                db.execute("INSERT INTO outbox VALUES (?,?,?,?,?,?)", (event_id, json.dumps(item, ensure_ascii=False), tries, due, delivered, kind))
            store.put(db, "identity", session["account_fingerprint"])
            store.put(db, "auth", "valid")
            store.put(db, "next", schedule["next"] if schedule["enabled"] else None)
            db.execute("INSERT INTO binding VALUES (1,?,NULL)", (json.dumps(session),))
            events = store._write(db, term, rows)
        return len(rows), len(events)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("export", "restore"):
        commands.add_parser(command).add_argument("file", type=Path)
    legacy = commands.add_parser("legacy")
    for name in ("exam-db", "control-db", "config"):
        legacy.add_argument("--" + name, type=Path, required=True)
    session = legacy.add_mutually_exclusive_group(required=True)
    session.add_argument("--auth", type=Path, help="Private legacy authentication file")
    session.add_argument("--encrypted-auth", type=Path, help="Encrypted .imauauth file from the WebUI")
    args = parser.parse_args()
    store = Store(args.data_dir)
    if args.command == "export":
        export_data(store, args.file)
    elif args.command == "restore":
        restore_data(store, args.file)
    else:
        auth = args.auth
        if args.encrypted_auth:
            auth = unseal(args.encrypted_auth.read_text(encoding="ascii").strip(), getpass.getpass("Backup passphrase: "))
        count, changes = asyncio.run(migrate(store, args.exam_db, args.control_db, args.config, auth))
        print(f"verified_records={count} actual_changes={changes}")


if __name__ == "__main__":
    main()
