"""Single-attempt lifecycle and private, transactional binding storage."""

import asyncio
import contextvars
import json
import logging
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx

from .exam_contract import AuthRequired, SyncError, verify
from .official_qr import AuthFlowError, LOCAL_LIMIT, OfficialQR, POLL_SECONDS


quiet = contextvars.ContextVar("imau_qr_quiet", default=False)


class HideAuthTraffic(logging.Filter):
    def filter(self, record):
        return not quiet.get()


class BindingStore:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.path = self.directory / "binding.sqlite3"

    def connection(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.directory.is_symlink() or self.path.is_symlink():
            raise OSError("Unsafe plugin data path")
        if os.name != "nt":
            self.directory.chmod(0o700)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        if os.name != "nt":
            self.path.chmod(0o600)
        db = sqlite3.connect(self.path, timeout=0.25)
        db.execute("""CREATE TABLE IF NOT EXISTS binding (
            id INTEGER PRIMARY KEY CHECK(id=1), session TEXT, snapshot TEXT
        )""")
        return db

    def load(self):
        with closing(self.connection()) as db:
            row = db.execute("SELECT session,snapshot FROM binding WHERE id=1").fetchone()
            if not row:
                return None, None
            return tuple(json.loads(item) if item else None for item in row)

    def save(self, state, term, records):
        snapshot = {"term": list(term), "records": records, "verified_at": state["captured_at"]}
        with closing(self.connection()) as db, db:
            db.execute("""INSERT INTO binding VALUES (1,?,?) ON CONFLICT(id)
                          DO UPDATE SET session=excluded.session,snapshot=excluded.snapshot""",
                       (json.dumps(state), json.dumps(snapshot, ensure_ascii=False)))

    def logout(self):
        with closing(self.connection()) as db, db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("UPDATE binding SET session=NULL WHERE id=1")


class QRManager:
    def __init__(self, store, factory=OfficialQR, poll_seconds=POLL_SECONDS, max_seconds=LOCAL_LIMIT):
        self.store, self.factory = store, factory
        self.poll_seconds, self.max_seconds = poll_seconds, max_seconds
        self.lock = asyncio.Lock()
        self.attempt = None
        self.restore_task = None
        self.state = "idle"
        self.binding = "unchecked"
        self.qr = None
        self.message = ""
        self.count = None
        self.restored = False
        self.log_filter = HideAuthTraffic()
        self.loggers = []

    def initialize(self, *, restore=True):
        for name in ("httpx", "httpcore", "httpcore.connection", "httpcore.http11", "httpcore.http2",
                     "httpcore.connection_pool", "httpcore.proxy", "httpcore.socks_proxy"):
            logger = logging.getLogger(name)
            logger.addFilter(self.log_filter)
            self.loggers.append(logger)
        if restore:
            self.restore_task = asyncio.create_task(self._restore())

    async def _restore(self):
        token = quiet.set(True)
        try:
            async with self.lock:
                state, snapshot = self.store.load()
                self.count = len(snapshot["records"]) if snapshot else None
                if not state:
                    self.binding = "unbound"
                    return
                try:
                    _, rows = await verify(state)
                except AuthRequired:
                    self.binding = "expired"
                    return
                except (SyncError, httpx.HTTPError):
                    self.binding = "unverified"
                    return
                self.count = len(rows)
                self.binding = "bound"
                self.restored = True
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            self.binding = "unverified"
        finally:
            quiet.reset(token)

    def status(self):
        return {"state": self.state, "binding": self.binding, "qr": self.qr, "message": self.message,
                "record_count": self.count, "restored": self.restored}

    async def cancel_active(self):
        task, self.attempt = self.attempt, None
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.qr = None

    async def start(self):
        async with self.lock:
            await self.cancel_active()
            self.state, self.message = "preparing", ""
            self.attempt = asyncio.create_task(self._flow())

    async def cancel(self):
        async with self.lock:
            await self.cancel_active()
            self.state, self.message = "cancelled", ""

    async def logout(self):
        async with self.lock:
            await self.cancel_active()
            self.store.logout()
            self.state, self.binding, self.message, self.restored = "idle", "unbound", "", False

    async def terminate(self):
        if self.restore_task and not self.restore_task.done():
            self.restore_task.cancel()
            await asyncio.gather(self.restore_task, return_exceptions=True)
        await self.cancel()
        for logger in self.loggers:
            logger.removeFilter(self.log_filter)
        self.loggers.clear()

    async def _flow(self):
        token = quiet.set(True)
        session = self.factory()
        try:
            async with asyncio.timeout(self.max_seconds):
                self.qr = await session.start()
                self.state = "waiting"
                while True:
                    await asyncio.sleep(self.poll_seconds)
                    status = await session.poll()
                    if status == "expired":
                        self.state = "expired"
                        return
                    if status == "scanned":
                        self.state = status
                        self.qr = None
                    if status == "confirmed":
                        break
                self.state, self.qr = "verifying", None
                session_state, term, rows = await session.complete()
                self.store.save(session_state, term, rows)
                self.state, self.binding, self.count, self.restored = "success", "bound", len(rows), False
        except TimeoutError:
            self.state, self.message = "expired", "本次认证已超时，请重新获取。"
        except AuthFlowError as error:
            self.state, self.message = "failed", str(error)
        except (SyncError, httpx.HTTPError, ValueError, OSError, sqlite3.Error):
            self.state, self.message = "failed", "未能验证考试查询。原有绑定已保留。"
        finally:
            self.qr = None
            await session.close()
            quiet.reset(token)
