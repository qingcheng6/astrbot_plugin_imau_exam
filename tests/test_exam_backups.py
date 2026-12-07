import sqlite3
import tempfile
import unittest
import json
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

from astrbot_plugin_imau_exam_qr.auth_backup import application_state, seal, unseal
from astrbot_plugin_imau_exam_qr.data_backup import export_data, restore_data
from astrbot_plugin_imau_exam_qr.migration import migrate
from astrbot_plugin_imau_exam_qr.official_qr import AuthFlowError
from astrbot_plugin_imau_exam_qr.store import Store


def auth():
    def cookie(host, path, name):
        return {"domain": host, "path": path, "name": name, "value": "test-only", "expires": -1, "secure": True}
    return {"captured_at": "2026-11-29T10:00:00+00:00", "account_fingerprint": "a" * 64,
            "storage": {"cookies": [cookie("ehallapp.imau.edu.cn", "/", "application"),
                                    cookie("ids.imau.edu.cn", "/", "login"),
                                    cookie("ehallapp.imau.edu.cn", "/separate", "other")], "origins": [{}]},
            "requests": {"bad": {"headers": {"Cookie": "ignored"}}}}


class BackupTests(unittest.TestCase):
    def test_encrypted_application_only_and_wrong_key(self):
        source = auth()
        key = "unit-test-backup-key"
        backup = seal(source, key)
        self.assertNotEqual(backup, seal(source, key))
        self.assertNotIn("test-only", backup)
        recovered = unseal(backup, key)
        self.assertEqual(recovered, application_state(source))
        self.assertEqual([c["name"] for c in recovered["storage"]["cookies"]], ["application"])
        self.assertFalse(recovered["storage"]["origins"])
        with self.assertRaises(AuthFlowError):
            unseal(backup, "a-different-backup-key")
        with self.assertRaises(AuthFlowError):
            unseal(backup[:-7], key)

    def test_database_snapshot_excludes_credentials_and_does_not_repeat_notifications(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "source")
            state = application_state(auth())
            store.save(state, ("2026", "1"), {})
            store.configure({"hours": 6, "enabled": False})
            with store.db() as db:
                store._queue(db, {"type": "auth_required", "event_id": "test-event"})
            backup = root / "backup.sqlite3"
            export_data(store, backup)
            self.assertNotIn(b"test-only", backup.read_bytes())
            with closing(sqlite3.connect(backup)) as db:
                self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='binding'").fetchone())
            store.notice_result(["test-event"], True)
            restore_data(store, backup)
            self.assertEqual(store.notice_batch(), [])
            self.assertEqual(store.credentials(), state)
            cold = Store(root / "clean")
            restore_data(cold, backup)
            self.assertIsNone(cold.credentials())
            self.assertEqual(cold.settings()["hours"], 6)

    def test_bad_version_does_not_clear_current_data(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "source")
            store.configure({"hours": 12})
            backup = root / "backup.sqlite3"
            export_data(store, backup)
            with closing(sqlite3.connect(backup)) as db, db:
                db.execute("PRAGMA user_version=123")
            with self.assertRaises(ValueError):
                restore_data(store, backup)
            self.assertEqual(store.settings()["hours"], 12)


class MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_preserves_same_account_snapshot_and_acknowledgements(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            samples = root / "sample.sqlite3"
            scheduler = root / "scheduler.sqlite3"
            config = root / "config.json"
            session = root / "session.json"
            config.write_text(json.dumps({"owner_uid": "1234567", "platform_id": "test-qq"}))
            session.write_text(json.dumps(auth()))
            exam = {"id": "simulated-id", "course_name": "fixture"}
            with closing(sqlite3.connect(samples)) as db, db:
                db.executescript("""
                    CREATE TABLE runtime_state(key,value);
                    CREATE TABLE exams(year,semester,wid,presence,payload);
                    CREATE TABLE term_snapshots(year,semester,sync_id);
                    CREATE TABLE sync_history(id,finished_at,result,received_count);
                    CREATE TABLE exam_events(seq,event_id,payload);
                    INSERT INTO runtime_state VALUES ('current_term','["2026","1"]');
                    INSERT INTO sync_history VALUES (1,'2026-11-28T07:00:00+08:00','success',1);
                    INSERT INTO term_snapshots VALUES ('2026','1',1);
                """)
                db.execute("INSERT INTO exams VALUES ('2026','1','simulated-id','present',?)", (json.dumps(exam),))
            with closing(sqlite3.connect(scheduler)) as db, db:
                db.executescript("""
                    CREATE TABLE config(key,value);
                    CREATE TABLE outbox(id,payload,available,tries,delivered);
                    INSERT INTO config VALUES ('schedule','{"hours":6,"enabled":false,"next":0}');
                    INSERT INTO outbox VALUES ('example-ack','{"type":"auth_recovered"}',0,1,'sent');
                """)
            store = Store(root / "target")
            with patch("astrbot_plugin_imau_exam_qr.migration.verify", new=AsyncMock(return_value=(("2026", "1"), {}))):
                with self.assertRaises(ValueError):
                    await migrate(store, samples, scheduler, config, session)
            self.assertEqual(store.feed()["history"], [])
            with patch("astrbot_plugin_imau_exam_qr.migration.verify",
                       new=AsyncMock(return_value=(("2026", "1"), {exam["id"]: exam}))):
                self.assertEqual(await migrate(store, samples, scheduler, config, session), (1, 0))
            self.assertEqual(len(store.feed()["history"]), 2)
            self.assertEqual(store.settings()["hours"], 6)
            self.assertFalse(store.settings()["enabled"])
            self.assertEqual(store.notice_batch(), [])
