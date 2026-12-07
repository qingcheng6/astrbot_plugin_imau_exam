import asyncio
import tempfile
import unittest
from pathlib import Path

from astrbot_plugin_imau_exam_qr.exam_contract import AuthRequired
from astrbot_plugin_imau_exam_qr.official_qr import AuthFlowError
from astrbot_plugin_imau_exam_qr.runtime import Runtime
from astrbot_plugin_imau_exam_qr.store import Store


TERM = ("2026", "1")
CREDS = {"captured_at": "one", "account_fingerprint": "account-one"}
ROW = {"id": "w1", "course_name": "示例考试", "academic_year": "2026", "semester": "1", "location": "甲楼"}
SETTINGS = {"owner_uid": "100001", "platform_id": "onebot", "notify_session": "onebot:FriendMessage:100001"}


class StandaloneTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name))
        self.store.configure(SETTINGS)
        self.store.save(CREDS, TERM, {"w1": ROW})

    def test_baseline_scope_and_missing_records(self):
        self.assertEqual(self.store.feed()["events"], [])
        self.assertEqual(self.store.notice_batch(), [])
        self.store.sync_done(CREDS, term=TERM, rows={"w1": {**ROW, "location": "乙楼"}})
        self.store.sync_done(CREDS, term=TERM, rows={})
        self.store.sync_done(CREDS, term=TERM, rows={})
        self.assertEqual([item["type"] for item in self.store.feed()["events"]], ["location_changed", "missing"])
        self.assertEqual(len(self.store.feed()["pending_confirmation"]), 1)
        self.store.sync_done(CREDS, term=("2026", "2"), rows={"w1": {**ROW, "semester": "2"}})
        self.assertEqual(len(self.store.feed()["events"]), 2)

    def test_account_switch_rejected_until_clear_and_paused_schedule_survives(self):
        self.store.configure({"enabled": False, "hours": 12})
        second = {**CREDS, "captured_at": "two", "account_fingerprint": "account-two"}
        with self.assertRaises(AuthFlowError):
            self.store.save(second, TERM, {})
        self.assertEqual(self.store.credentials(), CREDS)
        self.store.clear()
        self.store.save(second, TERM, {})
        self.assertEqual(self.store.feed()["events"], [])
        self.assertFalse(self.store.settings()["enabled"])
        self.assertEqual(self.store.settings()["hours"], 12)
        self.assertIsNone(self.store.due())

    async def test_expiry_is_deduped_and_preserves_snapshot_rebinding_recovers(self):
        calls = 0
        async def invalid(_):
            nonlocal calls
            calls += 1
            raise AuthRequired("test failure")
        async def no_send(*_): return False
        runtime = Runtime(self.store, no_send, read=invalid)
        self.assertEqual((await runtime.refresh())["state"], "failed")
        self.assertEqual((await runtime.refresh())["state"], "failed")
        self.assertEqual(calls, 1)
        self.assertIsNone(self.store.due())
        self.assertEqual(self.store.feed()["current_exams"][0]["location"], "甲楼")
        self.assertEqual([item["type"] for item in self.store.notice_batch()], ["auth_required"])
        self.store.save({**CREDS, "captured_at": "two"}, TERM, {"w1": ROW})
        self.assertEqual([item["type"] for item in self.store.notice_batch()], ["auth_required", "auth_recovered"])
        self.store.logout()
        self.assertEqual(self.store.notice_batch(), [])
        self.assertEqual(self.store.feed()["auth_status"], "missing")
        self.assertEqual(len(self.store.feed()["current_exams"]), 1)

    async def test_refresh_merges_scheduled_and_interactive_and_debounces(self):
        entered = asyncio.Event()
        gate = asyncio.Event()
        count = 0
        async def read(_):
            nonlocal count
            count += 1
            entered.set()
            await gate.wait()
            return TERM, {"w1": ROW}
        async def no_send(*_): return False
        runtime = Runtime(self.store, no_send, read=read)
        scheduled = asyncio.create_task(runtime.refresh(scheduled=True))
        await entered.wait()
        manual = asyncio.create_task(runtime.refresh())
        await asyncio.sleep(0)
        gate.set()
        self.assertEqual((await scheduled)["origin"], "new")
        self.assertEqual((await manual)["origin"], "joined")
        self.assertEqual((await runtime.refresh())["origin"], "recent")
        self.assertEqual(count, 1)
        await runtime.stop()

    async def test_batch_send_and_confirmed_events_survive_fresh_runtime(self):
        sent = []
        async def sender(dest, content):
            sent.append((dest, content))
            return True
        self.store.sync_done(CREDS, term=TERM, rows={
            "w1": {**ROW, "location": "乙楼"}, "w2": {**ROW, "id": "w2", "course_name": "另一门考试"},
        })
        first = Runtime(self.store, sender)
        await first.send_pending()
        second = Runtime(Store(self.store.directory), sender)
        await second.send_pending()
        self.assertEqual(len(sent), 1)
        self.assertIn("📕科目：", sent[0][1])
        self.assertIn("📗科目：", sent[0][1])

    async def test_repeated_start_and_stop_releases_tasks(self):
        async def sender(*_): return True
        runtime = Runtime(self.store, sender)
        runtime.start()
        tasks = runtime.scheduler, runtime.notifier
        runtime.start()
        self.assertEqual(tasks, (runtime.scheduler, runtime.notifier))
        await runtime.stop()
        self.assertTrue(all(task.done() for task in tasks))
        self.assertIsNone(runtime.scheduler)
        self.assertIsNone(runtime.notifier)

    def test_group_recipient_and_owner_transfer_with_history_are_rejected(self):
        with self.assertRaises(ValueError):
            self.store.configure({"notify_session": "onebot:GroupMessage:100001"})
        with self.assertRaises(ValueError):
            self.store.configure({"owner_uid": "100002", "notify_session": ""})
