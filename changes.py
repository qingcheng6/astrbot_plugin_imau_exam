"""Compare only normalized, term-scoped exam arrangements."""

import uuid

from .exam_contract import FIELD_MAP


TIME_FIELDS = {"exam_date", "start_time", "end_time", "display_time"}
LOCATION_FIELDS = {"location", "campus", "seat_number"}
OTHER_FIELDS = FIELD_MAP.keys() - TIME_FIELDS - LOCATION_FIELDS - {"id", "academic_year", "semester"}


def field_changes(before, after):
    changes = {}
    for kind, fields in (("time_changed", TIME_FIELDS), ("location_changed", LOCATION_FIELDS),
                         ("fields_changed", OTHER_FIELDS)):
        group = {}
        for field in sorted(fields):
            old, new = before.get(field), after.get(field)
            # Some groups omit the dedicated end timestamp while retaining the display range.
            if old != new and (field != "end_time" or (old is not None and new is not None)):
                group[field] = {"before": old, "after": new}
        if group:
            changes[kind] = group
    return changes


def arrangement(record):
    return {field: record.get(field) for field in FIELD_MAP}


def detect(term, previous, latest, *, baseline, sync_id, discovered_at):
    if baseline:
        return "baseline", []
    events = []

    def add(wid, kind, **details):
        name = "/".join((term[0], term[1], str(sync_id), wid, kind))
        events.append({"event_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "imau-examsync/" + name)),
                       "academic_year": term[0], "semester": term[1], "wid": wid,
                       "type": kind, "discovered_at": discovered_at, **details})

    for wid, record in sorted(latest.items()):
        old = previous.get(wid)
        if old is None:
            add(wid, "added", before=None, after=arrangement(record))
            continue
        if old["presence"] == "pending_confirmation":
            add(wid, "reappeared", before="pending_confirmation", after="present", exam=arrangement(record))
        for kind, fields in field_changes(old["record"], record).items():
            add(wid, kind, fields=fields, exam=arrangement(record))
    for wid in sorted(previous.keys() - latest.keys()):
        if previous[wid]["presence"] == "present":
            add(wid, "missing", before="present", after="pending_confirmation",
                exam=arrangement(previous[wid]["record"]))
    return ("changed" if events else "unchanged"), events
