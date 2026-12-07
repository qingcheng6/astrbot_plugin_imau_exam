import asyncio
import logging
import tempfile
import unittest
from pathlib import Path

from astrbot_plugin_imau_exam_qr.manager import BindingStore, HideAuthTraffic, QRManager, quiet
from astrbot_plugin_imau_exam_qr.official_qr import AuthFlowError, ENTRY, OfficialQR, parse_form, permitted_redirect


class FakeQR:
    def __init__(self, statuses=(), failure=False):
        self.statuses = iter(statuses)
        self.closed = False
        self.failure = failure

    async def start(self):
        return "example-only"

    async def poll(self):
        return next(self.statuses, "waiting")

    async def complete(self):
        if self.failure:
            raise AuthFlowError("考试查询失败")
        return {"captured_at": "2026-11-29T12:00:00+00:00"}, ("2026", "1"), {"example": {}}

    async def close(self):
        self.closed = True


class QRTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = BindingStore(Path(temp.name) / "data")

    def manager(self, *sessions):
        source = iter(sessions)
        return QRManager(self.store, factory=lambda: next(source), poll_seconds=0.002, max_seconds=0.5)

    async def test_waits_for_real_validation_before_saving(self):
        one = FakeQR(["scanned", "confirmed"])
        system = self.manager(one)
        await system.start()
        self.assertIsNone(self.store.load()[0])
        await system.attempt
        self.assertEqual(system.state, "success")
        self.assertTrue(one.closed)
        self.assertIsNone(system.qr)
        self.assertIsNotNone(self.store.load()[0])

    async def test_expiry_cancel_and_refresh_release_resources(self):
        one, two, three = FakeQR(["expired"]), FakeQR(), FakeQR()
        system = self.manager(one, two, three)
        await system.start()
        await system.attempt
        self.assertEqual(system.state, "expired")
        self.assertTrue(one.closed)
        self.assertIsNone(system.qr)
        await system.start()
        await asyncio.sleep(0.01)
        await system.start()
        await asyncio.sleep(0.01)
        self.assertTrue(two.closed)
        self.assertFalse(three.closed)
        await system.cancel()
        self.assertTrue(three.closed)
        self.assertIsNone(system.qr)

    async def test_failed_reauth_preserves_saved_data_and_logout_only_clears_session(self):
        seed = {"captured_at": "previous"}
        self.store.save(seed, ("2026", "1"), {"old": {}})
        failure = FakeQR(["confirmed"], failure=True)
        system = self.manager(failure)
        await system.start()
        await system.attempt
        self.assertEqual(system.state, "failed")
        self.assertEqual(self.store.load()[0], seed)
        await system.logout()
        self.assertIsNone(self.store.load()[0])
        self.assertIn("old", self.store.load()[1]["records"])

    def test_form_and_redirect_fails_closed(self):
        with self.assertRaises(AuthFlowError):
            parse_form('<form id="qrLoginForm" method="post" action="https://example.com"></form>')
        with self.assertRaises(AuthFlowError):
            permitted_redirect(ENTRY, 'https://example.com/')
        self.assertTrue(permitted_redirect(ENTRY, 'http://ids.imau.edu.cn/authserver/login').startswith('https:'))

    def test_auth_log_filter_is_context_local(self):
        guard = HideAuthTraffic()
        row = logging.LogRecord("httpx", 20, "", 1, "example", (), None)
        self.assertTrue(guard.filter(row))
        token = quiet.set(True)
        try:
            self.assertFalse(guard.filter(row))
        finally:
            quiet.reset(token)
        self.assertTrue(guard.filter(row))
