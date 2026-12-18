"""Deterministic scheduling domain logic (no I/O, no LLM).

All times are naive datetimes in Asia/Kolkata (IST, UTC+05:30). Interval merging,
gap calculation, conflict detection and iCalendar rendering live here so that
time math is never delegated to a language model.
"""
import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

IST_OFFSET = timedelta(hours=5, minutes=30)

# Priority weighting: exam/class_test > registered_class > society_meeting > optional_event
KIND_PRIORITY: dict[str, int] = {
    "exam": 100,
    "class_test": 90,
    "registered_class": 60,
    "society_meeting": 30,
    "optional_event": 10,
}

_EXAM_RE = re.compile(r"\b(mid[- ]?sem(ester)?|end[- ]?sem(ester)?|exam(ination)?|viva)\b", re.I)
_TEST_RE = re.compile(r"\b(quiz|class[- ]?test|ct\s?\d*|test|lab test)\b", re.I)
_MEETING_RE = re.compile(r"\b(meeting|general body|gbm|orientation|induction|recruitment)\b", re.I)


@dataclass(frozen=True)
class ScheduleItem:
    title: str
    start: datetime
    end: datetime
    kind: str = "optional_event"
    location: str = ""
    source: str = ""
    description: str = ""
    confirmed: bool = True

    @property
    def priority(self) -> int:
        return KIND_PRIORITY.get(self.kind, 0)

    @property
    def minutes(self) -> int:
        return int((self.end - self.start).total_seconds() // 60)


@dataclass(frozen=True)
class Conflict:
    winner: ScheduleItem
    loser: ScheduleItem
    overlap_start: datetime
    overlap_end: datetime

    @property
    def overlap_minutes(self) -> int:
        return int((self.overlap_end - self.overlap_start).total_seconds() // 60)


@dataclass
class DayPlan:
    day: date
    items: list[ScheduleItem] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    free_gaps: list[tuple[datetime, datetime]] = field(default_factory=list)


def classify_deadline_kind(title: str, urgency_weight: float = 1.0) -> str | None:
    """Return 'exam' / 'class_test' for timed assessments, else None (e.g. plain assignments)."""
    if _EXAM_RE.search(title or ""):
        return "exam"
    if _TEST_RE.search(title or ""):
        return "class_test"
    return None


def classify_event_kind(title: str, description: str = "") -> str:
    """Return 'society_meeting' for meeting-like events, else 'optional_event'."""
    if _MEETING_RE.search(f"{title} {description}"):
        return "society_meeting"
    return "optional_event"


def combine(day: date, hhmm: str, default: str = "00:00") -> datetime:
    """Combine a date with a 24-hour 'HH:MM' string."""
    m = re.match(r"^\s*(\d{1,2}):(\d{2})", hhmm or "")
    if not m:
        m = re.match(r"^(\d{2}):(\d{2})$", default)
    assert m is not None
    return datetime(day.year, day.month, day.day, int(m.group(1)), int(m.group(2)))


def merge_intervals(intervals: list[tuple[datetime, datetime]], tolerance_minutes: int = 0) -> list[tuple[datetime, datetime]]:
    """Merge overlapping or (within tolerance) adjacent intervals."""
    ordered = sorted((s, e) for s, e in intervals if e > s)
    if not ordered:
        return []
    tol = timedelta(minutes=tolerance_minutes)
    merged = [ordered[0]]
    for s, e in ordered[1:]:
        ps, pe = merged[-1]
        if s <= pe + tol:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def find_free_gaps(
    items: list[ScheduleItem],
    window_start: datetime,
    window_end: datetime,
    min_minutes: int = 15,
    tolerance_minutes: int = 5,
) -> list[tuple[datetime, datetime]]:
    """Free gaps inside [window_start, window_end] of at least min_minutes.

    Adjacent items separated by <= tolerance_minutes (passing time) are merged.
    """
    clipped = [
        (max(i.start, window_start), min(i.end, window_end))
        for i in items
        if i.end > window_start and i.start < window_end
    ]
    busy = merge_intervals(clipped, tolerance_minutes)
    gaps: list[tuple[datetime, datetime]] = []
    cursor = window_start
    for s, e in busy:
        if (s - cursor) >= timedelta(minutes=min_minutes):
            gaps.append((cursor, s))
        cursor = max(cursor, e)
    if (window_end - cursor) >= timedelta(minutes=min_minutes):
        gaps.append((cursor, window_end))
    return gaps


def detect_conflicts(items: list[ScheduleItem]) -> list[Conflict]:
    """Find all overlapping pairs; the higher-priority item wins (ties: earlier start, then title)."""
    ordered = sorted(items, key=lambda i: (i.start, i.end, i.title))
    conflicts: list[Conflict] = []
    for idx, a in enumerate(ordered):
        for b in ordered[idx + 1:]:
            if b.start >= a.end:
                break
            overlap_start = max(a.start, b.start)
            overlap_end = min(a.end, b.end)
            if overlap_end <= overlap_start:
                continue
            first, second = (a, b) if (a.priority, -a.start.timestamp()) >= (b.priority, -b.start.timestamp()) else (b, a)
            conflicts.append(Conflict(first, second, overlap_start, overlap_end))
    return conflicts


def merge_contiguous_classes(items: list[ScheduleItem], tolerance_minutes: int = 5) -> list[ScheduleItem]:
    """Merge back-to-back registered-class slots of the same course/room into one block."""
    result: list[ScheduleItem] = []
    for item in sorted(items, key=lambda i: (i.start, i.title)):
        if (
            result
            and item.kind == "registered_class"
            and result[-1].kind == "registered_class"
            and result[-1].title == item.title
            and result[-1].location == item.location
            and item.start - result[-1].end <= timedelta(minutes=tolerance_minutes)
        ):
            prev = result[-1]
            result[-1] = ScheduleItem(
                prev.title, prev.start, max(prev.end, item.end), prev.kind,
                prev.location, prev.source, prev.description, prev.confirmed,
            )
        else:
            result.append(item)
    return result


def build_day_plan(
    day: date,
    items: list[ScheduleItem],
    day_start: str = "08:00",
    day_end: str = "17:55",
    min_gap_minutes: int = 15,
) -> DayPlan:
    """Deterministic plan for a single day: sorted items, conflicts and free gaps."""
    todays = sorted((i for i in items if i.start.date() == day), key=lambda i: (i.start, i.end))
    plan = DayPlan(day=day, items=todays, conflicts=detect_conflicts(todays))
    plan.free_gaps = find_free_gaps(
        todays, combine(day, day_start), combine(day, day_end), min_gap_minutes
    )
    return plan


# --------------------------- iCalendar (RFC 5545) ---------------------------

def _ics_escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
        .replace("\r\n", "\\n").replace("\n", "\\n")
    )


def _fold(line: str) -> list[str]:
    """Fold a content line at 75 octets (RFC 5545 §3.1), never splitting a UTF-8 character."""
    out: list[str] = []
    current = ""
    limit = 75
    for ch in line:
        if len((current + ch).encode("utf-8")) > limit:
            out.append(current)
            current = " " + ch
            limit = 75
        else:
            current += ch
    out.append(current)
    return out


def _to_utc_stamp(dt: datetime) -> str:
    return (dt - IST_OFFSET).strftime("%Y%m%dT%H%M%SZ")


def render_ics(items: list[ScheduleItem], now: datetime | None = None, calendar_name: str = "KGP Schedule") -> str:
    """Render ScheduleItems into a valid iCalendar document (CRLF line endings)."""
    stamp = (now or datetime.now(timezone.utc).replace(tzinfo=None)).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//kgp-campus-mcp//Schedule Export//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_ics_escape(calendar_name)}",
        "X-WR-TIMEZONE:Asia/Kolkata",
    ]
    for item in sorted(items, key=lambda i: (i.start, i.title)):
        uid_seed = f"{item.kind}|{item.title}|{item.start.isoformat()}|{item.location}"
        uid = hashlib.sha1(uid_seed.encode("utf-8")).hexdigest() + "@kgp-campus-mcp"
        desc = f"Type: {item.kind}\\nPriority: {item.priority}"
        if item.description:
            desc += "\\n" + _ics_escape(item.description)
        if not item.confirmed:
            desc += "\\nTiming not confirmed"
        event = [
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"DTSTAMP:{stamp}",
            f"DTSTART:{_to_utc_stamp(item.start)}",
            f"DTEND:{_to_utc_stamp(item.end)}",
            f"SUMMARY:{_ics_escape(item.title)}",
            f"DESCRIPTION:{desc}",
            f"CATEGORIES:{_ics_escape(item.kind.upper())}",
            f"STATUS:{'CONFIRMED' if item.confirmed else 'TENTATIVE'}",
        ]
        if item.location:
            event.append(f"LOCATION:{_ics_escape(item.location)}")
        event.append("END:VEVENT")
        lines.extend(event)
    lines.append("END:VCALENDAR")
    folded: list[str] = []
    for line in lines:
        folded.extend(_fold(line))
    return "\r\n".join(folded) + "\r\n"
