"""One async coordinator for school requests and durable notifications."""

import asyncio
import sqlite3
import time

import httpx

from . import layout
from .exam_contract import AuthRequired, SyncError, TransientQueryError, verify
from .manager import quiet


DEBOUNCE = 60


class Runtime:
    def __init__(self, store, sender, *, scan_active=lambda: False, read=verify):
        self.store, self.sender, self.scan_active, self.read = store, sender, scan_active, read
        self.wake = asyncio.Event()
        self.running = self.scheduler = self.notifier = None
        self.last = None
        self.finished_at = 0
        self.interactive = False

    def start(self):
        if self.scheduler is None or self.scheduler.done():
            self.scheduler = asyncio.create_task(self._schedule())
        if self.notifier is None or self.notifier.done():
            self.notifier = asyncio.create_task(self._notices())

    async def stop(self):
        tasks = [task for task in (self.running, self.scheduler, self.notifier) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.running = self.scheduler = self.notifier = None

    async def cancel_read(self):
        if self.running and not self.running.done():
            self.running.cancel()
            await asyncio.gather(self.running, return_exceptions=True)
        self.running = None
        self.last = None

    async def refresh(self, *, scheduled=False):
        if self.scan_active():
            return {"state": "waiting", "reason": "扫码认证进行中"}
        if self.running and not self.running.done():
            self.interactive |= not scheduled
            return {**await asyncio.shield(self.running), "origin": "joined"}
        state = self.store.credentials()
        if not state:
            return {"state": "failed", "reason": "请到 AstrBot 管理面板扫码认证"}
        if not scheduled and self.last and time.monotonic() - self.finished_at < DEBOUNCE:
            return {**self.last, "events": [], "origin": "recent" if self.last["state"] == "success" else "backoff"}
        self.interactive = not scheduled
        self.running = asyncio.create_task(self._sync(state))
        return {**await asyncio.shield(self.running), "origin": "new"}

    async def _sync(self, state):
        token = quiet.set(True)
        try:
            for attempt in range(2):
                try:
                    async with asyncio.timeout(35):
                        term, rows = await self.read(state)
                    break
                except (httpx.NetworkError, httpx.TimeoutException, TransientQueryError, TimeoutError):
                    if attempt:
                        raise
                    await asyncio.sleep(2)
            events = self.store.sync_done(state, term=term, rows=rows, hold=100 if self.interactive else 0)
            self.last = {"state": "success", "events": events, "record_count": len(rows)} if events is not None else {"state": "failed", "reason": "绑定已变化"}
        except AuthRequired:
            reason = "教务认证已失效，请进入 AstrBot 管理面板重新扫码。"
            self.store.sync_done(state, error=reason, expired=True)
            self.last = {"state": "failed", "reason": reason}
        except (httpx.HTTPError, SyncError, OSError, TimeoutError):
            reason = "教务同步未成功，保留上次结果。"
            self.store.sync_done(state, error=reason)
            self.last = {"state": "failed", "reason": reason}
        except sqlite3.Error:
            self.last = {"state": "failed", "reason": "本地存储暂不可用。"}
        finally:
            self.finished_at = time.monotonic()
            quiet.reset(token)
        return self.last

    async def _schedule(self):
        while True:
            self.wake.clear()
            try:
                due = self.store.due()
                if due is not None and due <= time.time() and not self.scan_active():
                    self.store.due(advance=True)
                    await self.refresh(scheduled=True)
            except (sqlite3.Error, OSError):
                pass
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=2)
            except TimeoutError:
                pass

    async def send_pending(self):
        settings = self.store.settings()
        dest = settings["notify_session"]
        if not dest:
            return
        items = self.store.notice_batch()
        if not items:
            return
        test = bool(items[0].get("test"))
        items = [item for item in items if bool(item.get("test")) == test]
        ids = [item["event_id"] for item in items]
        text = layout.notifications(items, layout.now())
        if test and text:
            text = "测试通知｜仅用于迁移验收\n\n" + text
        try:
            success = bool(text and await asyncio.wait_for(self.sender(dest, text), timeout=20))
        except Exception:
            success = False
        self.store.notice_result(ids, success)

    async def _notices(self):
        while True:
            try:
                await self.send_pending()
            except (sqlite3.Error, OSError):
                pass
            await asyncio.sleep(5)
