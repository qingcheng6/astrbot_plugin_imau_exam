"""Pure local queries over the projected feed used by the plugin."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


SHANGHAI = ZoneInfo("Asia/Shanghai")
CHANGE_KINDS = {"all", "added", "time_changed", "location_changed", "fields_changed", "missing", "reappeared"}
SCHEDULE_MODES = {"all", "upcoming", "today", "tomorrow", "nearest"}


class QueryError(ValueError):
    pass


def timestamp(value):
    if not value:
        return None
    point = datetime.fromisoformat(value)
    return point.astimezone(SHANGHAI) if point.tzinfo else point.replace(tzinfo=SHANGHAI)


def status(feed, now, max_age_hours):
    synced = timestamp(feed.get("current_term_synced_at"))
    auth = feed.get("auth_status", "not_verified")
    attempt = feed.get("last_attempt_result")
    stale = synced is None or now - synced >= timedelta(hours=max_age_hours)
    return {
        "last_success_at": feed.get("last_success_at"), "current_term_synced_at": feed.get("current_term_synced_at"),
        "last_attempt_at": feed.get("last_attempt_at"), "last_attempt_result": attempt,
        "auth_status": auth, "last_failure": feed.get("last_failure"), "stale": stale,
        "potentially_outdated": stale or auth != "valid" or attempt != "success",
        "needs_manual_reauthentication": auth in {"missing", "manual_required"},
    }


def exam_output(record):
    return {key: value for key, value in record.items() if key not in {"id", "filter_end_at"}}


def calendar_date(value):
    point = date.fromisoformat(value)
    if value != point.isoformat():
        raise ValueError
    return point


def schedule(feed, now, *, mode="all", start_date="", end_date="", course="", include_course_code=False):
    if mode not in SCHEDULE_MODES:
        raise QueryError("无法识别考试查询范围。")
    try:
        start = calendar_date(start_date) if start_date else date.min
        end = calendar_date(end_date) if end_date else date.max
    except ValueError:
        raise QueryError("考试日期请使用 YYYY-MM-DD。") from None
    if start > end:
        raise QueryError("开始日期不能晚于结束日期。")
    if mode in {"today", "tomorrow"}:
        day = now.date() + timedelta(days=mode == "tomorrow")
        start, end = max(start, day), min(end, day)

    timed = mode in {"upcoming", "nearest"}
    subset = feed["upcoming_exams"] if timed else feed["current_exams"]
    course = course.strip().casefold()
    matches = []
    for record in subset:
        if course and course not in (record.get("course_name") or "").casefold():
            continue
        if timed:
            finish = timestamp(record.get("filter_end_at"))
            if finish is None or finish <= now:
                continue
        if start != date.min or end != date.max:
            value = record.get("exam_date")
            if not value or not start <= calendar_date(value) <= end:
                continue
        matches.append(record)
    matches.sort(key=lambda row: (row.get("exam_date") or "9999-12-31", row.get("start_time") or "99", row.get("course_name") or ""))
    if mode == "nearest":
        matches = [row for row in matches if row.get("exam_date") and row.get("start_time")][:1]
    exams = [exam_output(row) for row in matches]
    if not include_course_code:
        for row in exams:
            row.pop("course_code", None)
    return {"current_term": feed.get("current_term"), "exams": exams,
            "end_time_unknown_count": feed.get("end_time_unknown_count") if timed else 0}


def change_bound(value, latest=False):
    if not value:
        return None
    if len(value) == 10:
        return datetime.combine(calendar_date(value), time.max if latest else time.min, SHANGHAI)
    return timestamp(value)


def changes(feed, *, kind="all", since="", until=""):
    if kind not in CHANGE_KINDS:
        raise QueryError("无法识别考试变更类型。")
    try:
        start, end = change_bound(since), change_bound(until, latest=True)
    except ValueError:
        raise QueryError("变更时间请使用 YYYY-MM-DD 或 ISO 8601。") from None
    if start and end and start > end:
        raise QueryError("开始时间不能晚于结束时间。")
    result = []
    for event in feed["events"]:
        if kind != "all" and event.get("type") != kind:
            continue
        found = timestamp(event["discovered_at"])
        if (start and found < start) or (end and found > end):
            continue
        result.append({key: exam_output(value) if key in {"exam", "before", "after"} and isinstance(value, dict)
                       else value for key, value in event.items()})
    return {"events": result, "event_history_truncated": feed.get("event_history_truncated", False),
            "pending_confirmation": [exam_output(row) for row in feed["pending_confirmation"]]
            if kind in {"all", "missing"} and not (start or end) else []}
