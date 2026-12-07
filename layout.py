"""Deterministic plain-text layouts for QQ chat bubbles."""

import re
from collections import defaultdict
from datetime import date, datetime
from itertools import cycle

from .queries import SHANGHAI, timestamp


BOOKS = "📕📗📘📙"
BOOK_LINE = re.compile(rf"(?m)^[{BOOKS}](?=科目：)")
WEEK = "一二三四五六日"
DISPLAY = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日\s+(\d{1,2}:\d{2})\s*[-–—至]\s*(\d{1,2}:\d{2})")
MODES = {"all": "全部考试", "upcoming": "待考安排", "today": "今日考试", "tomorrow": "明日考试", "nearest": "最近考试"}
LABELS = {"added": "新增考试", "time_changed": "考试时间调整", "location_changed": "考试地点调整",
          "fields_changed": "考试信息调整", "missing": "暂时查不到，待确认", "reappeared": "重新查到"}
CHANGE_TITLES = {"added": "新增考试", "location_changed": "考场变更", "time_changed": "时间变更"}


def plain(value):
    return " ".join(str(value).split()) if value is not None else ""


def field(label, value):
    value = plain(value)
    return [f"{label}：{value}"] if value else []


def day(value, now, year=False):
    try:
        when = date.fromisoformat(value)
    except (ValueError, TypeError):
        return ""
    prefix = f"{when.year}年" if year or when.year != now.year else ""
    return f"{prefix}{when.month}月{when.day}日（周{WEEK[when.weekday()]}）"


def clock(value):
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?", value or "")
    return f"{int(match[1]):02}:{match[2]}" if match else ""


def when_fields(row):
    day_value = row.get("exam_date")
    start, end = clock(row.get("start_time")), clock(row.get("end_time"))
    display = DISPLAY.fullmatch(plain(row.get("display_time")))
    if display:
        try:
            shown_day = date(*(int(part) for part in display.group(1, 2, 3))).isoformat()
        except ValueError:
            shown_day = None
        shown_start, shown_end = clock(display[4]), clock(display[5])
        if shown_day and day_value in {None, shown_day} and start in {"", shown_start}:
            day_value = day_value or shown_day
            start, end = start or shown_start, end or shown_end
    return day_value, start, end


def time_range(start, end):
    if start and end:
        return f"{start} - {end}"
    return f"{start} 开始" if start else f"{end} 结束" if end else ""


def exam_lines(row, now, year=False, *, original=None):
    original = original or {}
    date_value, start, end = when_fields(row)
    old_date, old_start, old_end = when_fields(original)
    lines = field("📕科目", row.get("course_name"))
    lines += field("日期", day(date_value, now, year))
    if old_date and old_date != date_value:
        lines += field("原日期", day(old_date, now, year))
    lines += field("时间", time_range(start, end))
    if (old_start and old_start != start) or (old_end and old_end != end):
        lines += field("原时间", time_range(old_start, old_end))
    lines += field("地点", row.get("location"))
    if original.get("location") != row.get("location"):
        lines += field("原地点", original.get("location"))
    if original.get("course_name") != row.get("course_name"):
        lines += field("原科目", original.get("course_name"))
    lines += field("课码", row.get("course_code"))
    if original.get("course_code") != row.get("course_code"):
        lines += field("原课码", original.get("course_code"))
    return lines


def recent(value, now, year=False):
    try:
        point = timestamp(value)
    except (TypeError, ValueError):
        return ""
    if point is None:
        return ""
    word = {0: "今天", 1: "明天", -1: "昨天"}.get((point.date() - now.date()).days)
    if year or point.year != now.year:
        return f"{point.date().isoformat()} {point:%H:%M}"
    return f"{word or f'{point.month}月{point.day}日'} {point:%H:%M}"


def freshness(body):
    refresh = body.get("refresh") or {}
    sync = body.get("sync") or {}
    if refresh and refresh.get("state") != "success":
        problem = "刷新尚未完成" if refresh.get("state") == "waiting" else "本次未能刷新"
        hint = "\n请到管理面板重新扫码" if sync.get("needs_manual_reauthentication") else ""
        return sections("⚠️ 同步异常", f"{problem}\n暂用上次记录{hint}")
    if sync.get("potentially_outdated"):
        return sections("⚠️ 同步异常", "考试数据可能过期")
    return ""


def sections(*parts):
    return "\n\n".join(part for part in parts if part)


def message(*parts):
    content, warnings = [], []
    for part in filter(None, parts):
        blocks = iter(part.split("\n\n"))
        for block in blocks:
            if block == "⚠️ 同步异常":
                warnings.append(sections(block, next(blocks, "")))
            elif block:
                content.append(block)
    books = cycle(BOOKS)
    return BOOK_LINE.sub(lambda _: next(books), sections(*content, *dict.fromkeys(warnings)))


def schedule(body, now, mode="all", year=False):
    entries = ["\n".join(exam_lines(row, now, year)) for row in body.get("exams", [])]
    new_changes = body.get("changes_found_during_refresh", [])
    warning = freshness(body)
    empty = "缓存中没有符合的考试" if warning else "暂无符合的考试"
    unknown = "另有考试时间未确认" if body.get("end_time_unknown_count") else ""
    return message("📚 " + MODES.get(mode, "全部考试"), *(entries or [empty]), unknown,
                   notifications(new_changes, now, year) if new_changes else "", warning)


def exam(item):
    value = item.get("exam") or item.get("after")
    return value if isinstance(value, dict) else {}


def exam_key(row):
    return row.get("id") or tuple(row.get(key) for key in ("course_name", "course_code", "exam_date", "start_time"))


def change_details(items, include_course_code):
    current = dict(exam(items[-1]))
    previous, latest = {}, {}
    for item in items:
        for key, pair in item.get("fields", {}).items():
            previous.setdefault(key, pair.get("before"))
            latest[key] = pair.get("after")
    current = {**latest, **current}
    if not include_course_code:
        current.pop("course_code", None)
        previous.pop("course_code", None)
    return current, previous


def notifications(items, now, year=False, *, pending=(), include_course_code=False):
    groups = defaultdict(list)
    other = []
    for item in items:
        kind = item.get("type")
        if kind == "auth_required":
            other.append(sections("⚠️ 同步异常", "请到管理面板重新扫码\n考试数据可能过期"))
        elif kind == "auth_recovered":
            other.append(sections("✅ 考试同步", "教务认证已恢复"))
        elif kind in LABELS:
            key = (item.get("academic_year"), item.get("semester"), exam_key(exam(item)))
            groups[key].append(item)
    represented = {key[-1] for key in groups}
    pending_only = {exam_key(row): row for row in pending if exam_key(row) not in represented}
    kinds_in_message = {item["type"] for group in groups.values() for item in group}
    if pending_only:
        kinds_in_message.add("missing")
    title = CHANGE_TITLES.get(next(iter(kinds_in_message)), "考试变动") if len(kinds_in_message) == 1 else "考试变动"
    entries = []
    for group in groups.values():
        row, previous = change_details(group, include_course_code)
        kinds = dict.fromkeys(item["type"] for item in group)
        labels = [LABELS[kind] for kind in kinds if title != CHANGE_TITLES.get(kind)]
        entries.append("\n".join(exam_lines(row, now, year, original=previous) + labels))
    for row in pending_only.values():
        row = {key: value for key, value in row.items() if key != "course_code" or include_course_code}
        entries.append("\n".join(exam_lines(row, now, year) + [LABELS["missing"]]))
    return message(sections(f"🔔 {title}", *entries) if entries else "", *other)


def changes(body, now, year=False, include_course_code=False):
    text = notifications(body.get("events", []), now, year, pending=body.get("pending_confirmation", []),
                         include_course_code=include_course_code)
    warning = freshness(body)
    empty = "暂无法确认最新变动" if warning else "暂无符合的变动"
    older = "仅显示近期变动" if body.get("event_history_truncated") else ""
    return message(text or sections("🔔 考试变动", empty), older, warning)


def settings(body, now, year=False):
    lines = field("状态", "已开启" if body.get("enabled") else "已暂停")
    if body.get("hours"):
        lines += field("频率", f"每{body['hours']}小时")
    lines += field("下次", recent(body.get("next_at"), now, year))
    notice = "设置已生效" if body.get("verified") else ""
    return sections("⚙️ 自动采集", "\n".join(lines), notice)


def sync_status(body, now, year=False, include_auth=False):
    sync = body.get("sync", {})
    lines = field("成功", recent(sync.get("last_success_at"), now, year))
    lines += field("尝试", recent(sync.get("last_attempt_at"), now, year))
    if include_auth:
        states = {"valid": "正常", "missing": "需要登录", "manual_required": "需要重新登录",
                  "network_restricted": "网络受限", "not_verified": "尚未验证"}
        lines += field("认证", states.get(sync.get("auth_status")))
    if sync.get("needs_manual_reauthentication"):
        lines += ["请手动重新登录"]
    failure = sync.get("last_failure") or {}
    if failure.get("summary"):
        lines += field("失败", failure["summary"])
    return sections("⚙️ 考试同步", "\n".join(lines), freshness(body))


def now():
    return datetime.now(SHANGHAI)
