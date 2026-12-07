"""Independent ExamSync plugin for AstrBot 4.29.4."""

import asyncio
import json
import secrets
import sqlite3
import time
from hmac import compare_digest
from pathlib import Path

import httpx

from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.api.web import json_response, request
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType

from . import layout, queries
from .auth_backup import MAX_UPLOAD, seal, unseal
from .exam_contract import AuthRequired, SyncError, verify
from .manager import QRManager, quiet
from .official_qr import AuthFlowError
from .runtime import Runtime
from .store import Store


PLUGIN = "astrbot_plugin_imau_exam_qr"
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
SCAN_ACTIVE = {"preparing", "waiting", "scanned", "verifying"}
BACKUP_ACTIONS = ("export", "import", "verify")
BACKUP_ROUTES = {f"/{PLUGIN}/auth-{action}" for action in BACKUP_ACTIONS}
LEGACY_PLUGIN = Path(__file__).resolve().parent.parent / "astrbot_plugin_imau_exam"
PREVIEW_ONLY = (LEGACY_PLUGIN / "control.py").is_file() and (LEGACY_PLUGIN / "metadata.yaml").is_file()
PREVIEW_MESSAGE = "旧版考试服务仍在运行。当前只展示管理页入口，切换后才能绑定、同步或修改新版设置。"


def after_legacy_migration(decorator):
    # The legacy plugin uses the same global tool names. Do not register a second set.
    return (lambda handler: handler) if PREVIEW_ONLY else decorator


def disclosed(item, text):
    """A conservative match against text that the framework actually sent."""
    name = layout.exam(item).get("course_name")
    if not name or name not in text:
        return False
    kind = item["type"]
    if kind == "location_changed":
        place = item.get("fields", {}).get("location", {}).get("after")
        return bool(place and "".join(place.split()) in "".join(text.split())
                    and any(word in text for word in ("改", "调整", "变更")))
    words = {"added": ("新增",), "time_changed": ("时间调整", "时间变更", "改到", "改为"),
             "fields_changed": ("信息调整", "信息变更"), "missing": ("暂时查不到", "待确认"),
             "reappeared": ("重新查到", "重新出现")}
    if kind == "time_changed":
        fields = item.get("fields", {})
        value = next((fields[key]["after"] for key in ("start_time", "end_time", "exam_date", "display_time")
                      if key in fields and fields[key]["after"]), None)
        shown = layout.clock(value) or layout.day(value, layout.now())
        if not shown and value:
            day, start, end = layout.when_fields({"display_time": value})
            if day and start and end and layout.day(day, layout.now()) in text:
                shown = f"{start} - {end}"
        if not value or (value not in text and (not shown or shown not in text)):
            return False
    return any(word in text for word in words.get(kind, ()))


@register(PLUGIN, "IMAU-ExamSync", "教务考试查询、扫码与提醒", "0.2.4")
class ImauExam(Star):
    def __init__(self, context: Context, config: dict):
        super().__init__(context)
        self.owner = str(config.get("manager_username") or "").strip()
        self.developer_backup = config.get("developer_auth_backup") is True
        self.loopback_management = config.get("allow_loopback_management") is True
        self.loopback_proxy_peer = str(config.get("trusted_loopback_proxy_peer") or "").strip()
        self.store = Store(StarTools.get_data_dir(PLUGIN))
        self.auth = QRManager(self.store)
        self.operations = asyncio.Lock()
        self.engine = Runtime(self.store, self._send_notice,
                              scan_active=lambda: self.auth.state in SCAN_ACTIVE or self.operations.locked())
        self.max_age_hours = max(1, int(config.get("max_age_hours") or 7))
        self.confirmation = None
        for route, method, handler in (
            ("status", "GET", self.web_status), ("start", "POST", self.web_start), ("cancel", "POST", self.web_cancel),
            ("logout", "POST", self.web_logout), ("sync", "POST", self.web_sync), ("settings", "POST", self.web_settings),
            ("clear-challenge", "POST", self.clear_challenge), ("clear", "POST", self.web_clear),
        ):
            endpoint = self.preview_reject if PREVIEW_ONLY and route != "status" else handler
            context.register_web_api(f"/{PLUGIN}/{route}", endpoint, [method], "IMAU ExamSync")
    def register_backup_routes(self):
        self.unregister_backup_routes()
        if self.developer_backup and not PREVIEW_ONLY:
            for action in BACKUP_ACTIONS:
                async def endpoint(action=action):
                    return await self.web_auth_backup(action)
                self.context.register_web_api(f"/{PLUGIN}/auth-{action}", endpoint, ["POST"], "IMAU ExamSync")

    def unregister_backup_routes(self):
        routes = self.context.registered_web_apis
        routes[:] = [entry for entry in routes if entry[0] not in BACKUP_ROUTES]

    async def initialize(self):
        self.register_backup_routes()
        if PREVIEW_ONLY:
            return
        self.auth.initialize(restore=False)
        self.engine.start()

    async def terminate(self):
        self.unregister_backup_routes()
        if PREVIEW_ONLY:
            return
        await self.engine.stop()
        await self.auth.terminate()

    def _allowed(self, event):
        if (not isinstance(event, AstrMessageEvent) or event.get_platform_name() != "aiocqhttp"
                or not event.is_private_chat() or event.get_group_id()):
            return False
        settings = self.store.settings()
        return bool(settings["owner_uid"] and settings["platform_id"]) and (
            settings["owner_uid"], settings["platform_id"]
        ) == (event.get_sender_id(), event.get_platform_id())

    async def _send_notice(self, dest, text):
        settings = self.store.settings()
        session = MessageSession.from_str(dest)
        if (settings["notify_session"] != dest or session.message_type != MessageType.FRIEND_MESSAGE
                or session.session_id != settings["owner_uid"] or session.platform_name != settings["platform_id"]):
            return False
        if not any(p.meta().id == session.platform_name and p.meta().name == "aiocqhttp"
                   for p in self.context.platform_manager.platform_insts):
            return False
        return await self.context.send_message(session, MessageChain().message(text))

    def authorized_manager(self):
        actual_name = request.username
        return bool(self.owner and isinstance(actual_name, str) and compare_digest(self.owner.encode(), actual_name.encode()))

    def authorized(self):
        if not self.authorized_manager():
            return False
        raw = getattr(request, "_request", None)
        url = getattr(raw, "url", None)
        peer = getattr(raw, "scope", {}).get("client")
        if getattr(url, "scheme", None) == "https":
            return True
        if (not self.loopback_management or not peer or not url or url.scheme != "http"
                or url.hostname not in {"localhost", "127.0.0.1", "::1"}):
            return False
        if peer[0] in {"127.0.0.1", "::1"}:
            return True
        # The published Docker port must be bound to host loopback and reached through a trusted tunnel.
        if peer[0] != self.loopback_proxy_peer:
            return False
        return raw.method in {"GET", "HEAD"} or raw.headers.get("origin") == f"http://{url.netloc}"

    def respond(self, value=None, code=200):
        if value is None:
            value = {"error": "需要 HTTPS 和已配置的 AstrBot 管理账号。"}
        return json_response(value, status_code=code, headers=NO_STORE)

    def overview(self):
        feed = self.store.feed()
        state = self.auth.status()
        state.update(binding={"valid": "bound", "manual_required": "expired"}.get(feed["auth_status"], "unbound"),
                     record_count=len(feed["current_exams"]), settings=self.store.settings(), **feed)
        if state["binding"] != "bound" and state["state"] == "success":
            state["state"] = "idle"
        if self.developer_backup:
            state["developer_backup"] = self.store.authentication_info()
        return state

    async def web_status(self):
        if PREVIEW_ONLY:
            return self.respond({"preview": True, "message": PREVIEW_MESSAGE}) if self.authorized_manager() else self.respond(code=403)
        return self.respond(self.overview()) if self.authorized() else self.respond(code=403)

    async def preview_reject(self):
        return self.respond({"error": PREVIEW_MESSAGE}, 409) if self.authorized_manager() else self.respond(code=403)

    async def web_auth_backup(self, action):
        if not self.developer_backup or not self.authorized():
            return self.respond(code=403)
        try:
            raw = request._request
            if int(raw.headers.get("content-length", "0")) > MAX_UPLOAD + 8192:
                return self.respond({"error": "认证备份过大。"}, 413)
            body = await request.json(default={})
            if not isinstance(body, dict):
                raise ValueError
            async with self.operations:
                if self.auth.state in SCAN_ACTIVE:
                    return self.respond({"error": "请先完成或取消当前扫码。"}, 409)
                await self.engine.cancel_read()
                candidate = (await asyncio.to_thread(unseal, body.get("backup"), body.get("password"))
                             if action == "import" else self.store.credentials())
                if not candidate:
                    raise AuthFlowError("当前没有可用认证，请重新扫码。")
                probe = dict(candidate)
                token = quiet.set(True)
                try:
                    async with asyncio.timeout(25):
                        term, rows = await verify(probe, require_identity=True)
                finally:
                    quiet.reset(token)
                if action == "import":
                    self.store.save(probe, term, rows)
                elif not self.store.record_auth_validation(candidate):
                    raise AuthFlowError("认证已变更，请重试。")
                result = {"authentication": self.store.authentication_info(), "count": len(rows)}
                if action == "export":
                    result["backup"] = await asyncio.to_thread(seal, probe, body.get("password"))
                return self.respond(result)
        except AuthRequired:
            return self.respond({"error": "无法验证会话或账号身份。若认证过期，请重新扫码。"}, 409)
        except AuthFlowError as error:
            return self.respond({"error": str(error)}, 400)
        except (ValueError, TypeError, OSError, sqlite3.Error, httpx.HTTPError, SyncError, TimeoutError):
            return self.respond({"error": "操作未完成，原有绑定及考试数据已保留。"}, 400)
        finally:
            self.engine.wake.set()

    async def web_start(self):
        if not self.authorized():
            return self.respond(code=403)
        async with self.operations:
            await self.engine.cancel_read()
            await self.auth.start()
        return self.respond(self.overview())

    async def web_cancel(self):
        if not self.authorized():
            return self.respond(code=403)
        async with self.operations:
            await self.auth.cancel()
        self.engine.wake.set()
        return self.respond(self.overview())

    async def web_logout(self):
        if not self.authorized():
            return self.respond(code=403)
        async with self.operations:
            await self.engine.cancel_read()
            await self.auth.logout()
        return self.respond(self.overview())

    async def web_sync(self):
        if not self.authorized():
            return self.respond(code=403)
        result = await self.interactive_refresh()
        return self.respond({**self.overview(), "refresh": result})

    async def interactive_refresh(self):
        try:
            async with asyncio.timeout(24):
                return await self.engine.refresh()
        except TimeoutError:
            return {"state": "waiting", "reason": "同步还在进行，暂用上次结果。"}

    async def web_settings(self):
        if not self.authorized():
            return self.respond(code=403)
        try:
            self.store.configure(await request.json(default={}))
        except ValueError as error:
            return self.respond({"error": str(error)}, 400)
        self.engine.wake.set()
        return self.respond(self.overview())

    async def clear_challenge(self):
        if not self.authorized():
            return self.respond(code=403)
        token = secrets.token_urlsafe(24)
        self.confirmation = (token, time.monotonic() + 60)
        return self.respond({"confirmation": token})

    async def web_clear(self):
        if not self.authorized():
            return self.respond(code=403)
        data = await request.json(default={})
        if not isinstance(data, dict) or not isinstance(data.get("confirmation"), str):
            return self.respond({"error": "需要确认后才能清除考试数据。"}, 400)
        async with self.operations:
            confirmation, self.confirmation = self.confirmation, None
            if not confirmation or confirmation[1] <= time.monotonic() or not compare_digest(confirmation[0], data["confirmation"]):
                return self.respond({"error": "清除确认无效或已过期。"}, 400)
            await self.engine.stop()
            await self.engine.cancel_read()
            await self.auth.cancel()
            try:
                self.store.clear()
                self.auth.state = "idle"
            finally:
                self.engine.start()
        return self.respond(self.overview())

    def _result(self, event, name, body, render):
        text = body.get("error") or render(body, layout.now())
        parts = event.get_extra("imau_exam_qq_layout", {})
        part = (*parts.get("exams", ()), text) if name == "exams" else text
        event.set_extra("imau_exam_qq_layout", {**parts, name: part})
        return json.dumps({**body, "qq_text": text,
                           "qq_format": "考试部分使用 qq_text。其他问题的回答请在另起一行写【其他回答】后继续。"},
                          ensure_ascii=False)

    @after_legacy_migration(filter.on_decorating_result())
    async def format_exam_reply(self, event: AstrMessageEvent):
        if not self._allowed(event):
            return
        parts = event.get_extra("imau_exam_qq_layout", {})
        result = event.get_result()
        if not parts or not result or not result.get_plain_text():
            return
        remainder = result.get_plain_text().partition("【其他回答】")[2].strip()
        exams = dict.fromkeys(parts.get("exams", ()))
        text = layout.message(*exams, parts.get("changes"), parts.get("sync"), parts.get("settings"), remainder)
        result.chain = [Plain(text),
                        *(item for item in result.chain if not isinstance(item, Plain))]

    async def _query(self, event, action=None, *, live=False, name="sync", render=layout.sync_status, **parameters):
        if not self._allowed(event):
            return '{"error":"not_authorized"}'
        refreshed = None
        if live:
            try:
                refreshed = await self.interactive_refresh()
            except (OSError, ValueError, KeyError, RuntimeError, TimeoutError):
                refreshed = {"state": "failed", "reason": "即时同步通道暂不可用，以下为上一次成功的数据"}
        try:
            feed = self.store.feed()
            now = queries.datetime.now(queries.SHANGHAI)
            health = queries.status(feed, now, self.max_age_hours)
            result = action(feed, now, **parameters) if action else {}
            if refreshed is not None:
                new_events = refreshed.get("events", []) if refreshed.get("origin") != "recent" else []
                if new_events:
                    previous = event.get_extra("imau_exam_disclosure", {})
                    event.set_extra("imau_exam_disclosure", {**previous, **{item["event_id"]: item for item in new_events}})
                    if "exams" in result:
                        result["changes_found_during_refresh"] = new_events
                result["refresh"] = {key: value for key, value in refreshed.items() if key != "events"}
            if action is None or health["potentially_outdated"]:
                result["sync"] = health
            return self._result(event, name, result, render)
        except queries.QueryError as error:
            return self._result(event, name, {"error": str(error)}, render)
        except (OSError, ValueError, TypeError, KeyError):
            return self._result(event, name, {"error": "⚠️ 同步异常\n\n暂时无法核实考试信息"}, render)

    @after_legacy_migration(filter.after_message_sent())
    async def confirm_disclosed_changes(self, event: AstrMessageEvent):
        if not self._allowed(event):
            return
        pending = event.get_extra("imau_exam_disclosure", {})
        sent = event.get_result()
        if not pending or not sent:
            return
        text = sent.get_plain_text()
        ids = [key for key, item in pending.items() if disclosed(item, text)]
        if ids:
            try:
                self.store.notice_result(ids[:50], True, label="shown")
            except (OSError, ValueError, RuntimeError, TimeoutError, sqlite3.Error):
                pass

    @after_legacy_migration(filter.llm_tool(name="get_exam_schedule"))
    async def get_exam_schedule(self, event: AstrMessageEvent, mode: str = "all", start_date: str = "",
                                end_date: str = "", course: str = "", include_course_code: bool = False,
                                include_year: bool = False) -> str:
        """请求刷新并查询当前考试安排。使用 qq_text 作为考试部分，保留实际换行和异常提示。

        Args:
            mode(string): all 全部，upcoming 尚未结束，today 今日，tomorrow 明日，nearest 最近一场尚未结束；默认 all。
            start_date(string): 可选开始日期，YYYY-MM-DD，含当天，留空不限。
            end_date(string): 可选结束日期，YYYY-MM-DD，含当天，留空不限。
            course(string): 可选课程名称或名称片段，留空不限。
            include_course_code(boolean): 仅用户明确问课程代码时设为真，默认 false。
            include_year(boolean): 仅用户明确要求年份时设为真；跨年考试会自动显示年份。
        """
        return await self._query(event, queries.schedule, live=True, name="exams",
                                 render=lambda body, now: layout.schedule(body, now, mode, include_year),
                                 mode=mode, start_date=start_date, end_date=end_date, course=course,
                                 include_course_code=include_course_code)

    @after_legacy_migration(filter.llm_tool(name="get_exam_changes"))
    async def get_exam_changes(self, event: AstrMessageEvent, kind: str = "all", since: str = "",
                               until: str = "", include_year: bool = False, include_course_code: bool = False) -> str:
        """刷新并查询考试安排变更。missing 表示教务系统暂时查不到，仍待确认。refresh 失败、等待或快照可能过期时，说明时效性，空结果不能证明没有变化。origin=recent 表示短时复用。

        Args:
            kind(string): all 全部，added 新增，time_changed 时间变化，location_changed 考场变化，fields_changed 其他字段变化，missing 待确认消失，reappeared 重新出现。
            since(string): 可选发现时间下限，使用上海日期 YYYY-MM-DD 或 ISO 8601，留空不限。
            until(string): 可选发现时间上限，使用上海日期 YYYY-MM-DD 或 ISO 8601，留空不限。
            include_year(boolean): 仅用户明确要求年份时设为真；跨年会自动显示年份。
            include_course_code(boolean): 仅用户明确询问课程代码的变更时设为真，默认 false。
        """
        return await self._query(event, lambda feed, now: queries.changes(feed, kind=kind, since=since, until=until),
                                 live=True, name="changes",
                                 render=lambda body, now: layout.changes(body, now, include_year, include_course_code))

    @after_legacy_migration(filter.llm_tool(name="get_exam_sync_status"))
    async def get_exam_sync_status(self, event: AstrMessageEvent, include_auth: bool = False, include_year: bool = False) -> str:
        """查看考试同步状态，使用 qq_text 原格式。不会启动同步。

        Args:
            include_auth(boolean): 用户明确询问认证状态时设为真，默认 false。
            include_year(boolean): 用户明确询问年份时设为真，默认 false。
        """
        return await self._query(event, render=lambda body, now: layout.sync_status(body, now, include_year, include_auth))

    async def _settings(self, event, op, **parameters):
        if not self._allowed(event):
            return '{"error":"not_authorized"}'
        try:
            state = self.store.settings()
            if op != "settings":
                key, value = next(iter(parameters.items()))
                state = {**self.store.configure({key: value}), "verified": True}
                self.engine.wake.set()
            public = {key: state[key] for key in ("hours", "enabled", "next_at", "verified") if key in state}
            return self._result(event, "settings", public, layout.settings)
        except (OSError, ValueError, RuntimeError, TimeoutError):
            return self._result(event, "settings", {"error": "⚠️ 未能核实设置是否生效"}, layout.settings)

    @after_legacy_migration(filter.llm_tool(name="get_exam_sync_interval"))
    async def get_exam_sync_interval(self, event: AstrMessageEvent) -> str:
        """查看考试自动采集频率、暂停状态及下次执行时间。"""
        return await self._settings(event, "settings")

    @after_legacy_migration(filter.llm_tool(name="set_exam_sync_interval"))
    async def set_exam_sync_interval(self, event: AstrMessageEvent, hours: int) -> str:
        """仅在用户明确要求时设置考试自动采集频率。只在返回 verified=true 时确认成功。请求不会改变暂停状态。

        Args:
            hours(number): 小时间隔，只允许 1、3、6、12 或 24 的整数。
        """
        if not self._allowed(event):
            return '{"error":"not_authorized"}'
        if type(hours) not in (int, float) or hours not in (1, 3, 6, 12, 24):
            return '{"error":"只支持 1、3、6、12、24 小时。"}'
        return await self._settings(event, "interval", hours=int(hours))

    @after_legacy_migration(filter.llm_tool(name="set_exam_auto_sync"))
    async def set_exam_auto_sync(self, event: AstrMessageEvent, enabled: bool) -> str:
        """仅在用户明确要求时暂停或恢复自动采集。只在返回 verified=true 时确认成功。暂停不影响实时查询。

        Args:
            enabled(boolean): true 恢复，false 暂停。
        """
        return await self._settings(event, "auto", enabled=enabled)
