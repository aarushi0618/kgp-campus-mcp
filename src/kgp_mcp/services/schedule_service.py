"""Application service: merges classes, exams/tests and events into one deterministic schedule."""
import logging
import os
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from kgp_mcp.domain.scheduling import (
    IST_OFFSET,
    ScheduleItem,
    classify_deadline_kind,
    classify_event_kind,
    combine,
    merge_contiguous_classes,
    render_ics,
)
from kgp_mcp.infrastructure import database as db_mod
from kgp_mcp.infrastructure.cache import get_cache

logger = logging.getLogger(__name__)

_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
EXAM_MINUTES = 120
TEST_MINUTES = 60
EVENT_MINUTES = 60


def _webhook_path() -> Path:
    # Imported lazily so tests can monkeypatch planner_service.WEBHOOK_SQLITE_PATH.
    from kgp_mcp.services import planner_service

    return planner_service.WEBHOOK_SQLITE_PATH


def parse_date(value: str) -> date:
    """Parse 'YYYY-MM-DD' (raises ValueError with a clear message otherwise)."""
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"Invalid date '{value}': expected YYYY-MM-DD") from exc


def resolve_user_id(user_id: str | None) -> str | None:
    """Use the given roll number, else $ROLL_NUMBER, else the single synced user in campus_cache.db."""
    if user_id and user_id.strip():
        return user_id.strip().upper()
    env = os.environ.get("ROLL_NUMBER", "").strip()
    if env:
        return env.upper()
    if not db_mod.DB_PATH.exists():
        return None
    with sqlite3.connect(db_mod.DB_PATH) as conn:
        try:
            users = [r[0] for r in conn.execute("SELECT DISTINCT user_id FROM user_classes").fetchall()]
        except sqlite3.OperationalError:
            return None
    return users[0] if len(users) == 1 else None


def class_items(classes: list[dict[str, Any]], start: date, end: date) -> list[ScheduleItem]:
    """Expand weekly class rows into dated ScheduleItems within [start, end]."""
    items: list[ScheduleItem] = []
    day = start
    while day <= end:
        weekday = _WEEKDAYS[day.weekday()]
        for c in classes:
            if c.get("day_of_week") != weekday:
                continue
            s = db_mod.normalize_time_24h(c.get("start_time"))
            e = db_mod.normalize_time_24h(c.get("end_time"))
            if db_mod.parse_time_to_minutes(s) is None or db_mod.parse_time_to_minutes(e) is None:
                continue
            code = str(c.get("course_code") or "")
            name = str(c.get("course_name") or code)
            items.append(ScheduleItem(
                title=f"{code} {name}".strip(),
                start=combine(day, s),
                end=combine(day, e),
                kind="registered_class",
                location=str(c.get("location") or ""),
                source="erp_shadow_sync",
            ))
        day += timedelta(days=1)
    return merge_contiguous_classes(items)


def load_webhook_range(
    user_id: str, start: date, end: date, db_path: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read WhatsApp events and academic deadlines in [start, end] from the local webhook SQLite DB."""
    path = db_path or _webhook_path()
    if not path.exists():
        return [], []
    s, e = start.isoformat(), end.isoformat()
    events: list[dict[str, Any]] = []
    deadlines: list[dict[str, Any]] = []
    try:
        with sqlite3.connect(path) as conn:
            conn.row_factory = sqlite3.Row
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "whatsapp_events" in tables:
                events = [dict(r) for r in conn.execute(
                    "SELECT * FROM whatsapp_events WHERE event_date >= ? AND event_date <= ?", (s, e))]
            if "academic_deadlines" in tables:
                deadlines = [dict(r) for r in conn.execute(
                    "SELECT * FROM academic_deadlines WHERE UPPER(user_id) = ? AND due_date >= ? AND due_date <= ?",
                    (user_id.upper(), s, e))]
    except sqlite3.Error as exc:
        logger.warning(f"Could not read webhook DB {path}: {exc}")
    return events, deadlines


def deadline_items(deadlines: list[dict[str, Any]]) -> list[ScheduleItem]:
    """Only timed assessments (exams / tests / quizzes) become calendar blocks."""
    items: list[ScheduleItem] = []
    for d in deadlines:
        title = str(d.get("title") or "")
        urgency = float(d.get("urgency_weight") or 1.0)
        kind = classify_deadline_kind(title, urgency)
        if kind is None:
            continue
        try:
            day = parse_date(str(d.get("due_date") or ""))
        except ValueError:
            continue
        start = combine(day, str(d.get("due_time") or "09:00"))
        minutes = EXAM_MINUTES if kind == "exam" else TEST_MINUTES
        code = str(d.get("course_code") or "").strip()
        items.append(ScheduleItem(
            title=f"{kind.replace('_', ' ').title()}: {title}" + (f" ({code})" if code else ""),
            start=start, end=start + timedelta(minutes=minutes), kind=kind, source="academic_deadlines",
        ))
    return items


def webhook_event_items(events: list[dict[str, Any]]) -> list[ScheduleItem]:
    items: list[ScheduleItem] = []
    for ev in events:
        raw_time = str(ev.get("event_time") or "")
        if db_mod.parse_time_to_minutes(raw_time) is None:
            continue  # cannot place an event without a time
        try:
            day = parse_date(str(ev.get("event_date") or ""))
        except ValueError:
            continue
        title = str(ev.get("event_title") or "Campus event")
        start = combine(day, db_mod.normalize_time_24h(raw_time))
        items.append(ScheduleItem(
            title=title, start=start, end=start + timedelta(minutes=EVENT_MINUTES),
            kind=classify_event_kind(title, str(ev.get("description") or "")),
            location=str(ev.get("venue") or ""), source="whatsapp_events",
            description=str(ev.get("description") or ""),
        ))
    return items


def _parse_event_datetime(raw: str) -> datetime | None:
    """Parse an ISO timestamp (date-time only) into naive IST; date-only values return None."""
    if "T" not in raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None) + IST_OFFSET
    return dt


def gymkhana_cache_items(start: date, end: date) -> list[ScheduleItem]:
    """Gymkhana events from the SQLite cache (key 'gymkhana_events') that have a confirmed time."""
    cached = get_cache("gymkhana_events")
    items: list[ScheduleItem] = []
    for raw in cached or []:
        meta = raw.get("metadata", {}) if isinstance(raw, dict) else {}
        if raw.get("timing_confirmed") is False:
            continue
        dt = _parse_event_datetime(str(meta.get("event_date") or ""))
        if dt is None or not (start <= dt.date() <= end):
            continue
        title = str(raw.get("title") or "Gymkhana event")
        items.append(ScheduleItem(
            title=title, start=dt, end=dt + timedelta(minutes=EVENT_MINUTES),
            kind=classify_event_kind(title, str(raw.get("description") or "")),
            location=str(meta.get("venue") or ""), source="gymkhana",
        ))
    return items


async def build_schedule(
    user_id: str, start: date, end: date, include_gymkhana: bool = True,
) -> list[ScheduleItem]:
    """All schedule items for [start, end]: classes + exams/tests + campus events."""
    classes = await db_mod.get_classes(user_id)
    events, deadlines = load_webhook_range(user_id, start, end)
    items = class_items(classes, start, end) + deadline_items(deadlines) + webhook_event_items(events)
    if include_gymkhana:
        items += gymkhana_cache_items(start, end)
    return sorted(items, key=lambda i: (i.start, i.end, i.title))


async def export_schedule_ics(
    start_date: str, end_date: str, output_path: str, user_id: str | None = None,
) -> dict[str, Any]:
    """Write a merged .ics file; returns a structured summary (never raises on bad input)."""
    try:
        start, end = parse_date(start_date), parse_date(end_date)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if end < start:
        return {"ok": False, "error": "end_date must be on or after start_date"}
    if (end - start).days > 366:
        return {"ok": False, "error": "Date range too large (max 366 days)"}

    user = resolve_user_id(user_id)
    if not user:
        return {"ok": False, "error": "No user_id given and none could be inferred; pass your Roll Number."}

    items = await build_schedule(user, start, end)
    if not items:
        return {"ok": False, "error": f"No schedule items for {user} between {start} and {end}. Run erp_shadow_sync.py first."}

    out = Path(output_path).expanduser()
    if out.suffix.lower() != ".ics":
        out = out.with_suffix(".ics")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_ics(items, calendar_name=f"KGP Schedule {user}"), encoding="utf-8", newline="")
    counts: dict[str, int] = {}
    for i in items:
        counts[i.kind] = counts.get(i.kind, 0) + 1
    return {"ok": True, "path": str(out), "user_id": user, "events": len(items), "by_kind": counts}
