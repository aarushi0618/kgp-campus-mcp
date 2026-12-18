"""Shared helpers for classifying and normalizing scraped campus events."""
import re
from datetime import datetime
from typing import Literal

from kgp_mcp.infrastructure.database import normalize_time_24h, parse_time_to_minutes

EventSubtype = Literal["election", "cultural", "technical", "sports", "notice"]

_SUBTYPE_RULES: list[tuple[EventSubtype, re.Pattern[str]]] = [
    ("election", re.compile(r"\b(election|nomination|polling|vote|voting|candidate|manifesto|senate|secretary|president)\b", re.I)),
    ("sports", re.compile(r"\b(sport|cricket|football|hockey|basketball|tennis|athletic|marathon|gc|inter[- ]?(hall|iit)|tournament|match)\b", re.I)),
    ("technical", re.compile(r"\b(hackathon|workshop|coding|robotics|tech|ai|ml|programming|cyber|competition|devops|open source|lecture series)\b", re.I)),
    ("cultural", re.compile(r"\b(cultural|music|dance|drama|dramatics|theatre|fest|spring fest|film|photography|art|quiz|literary|debate|band)\b", re.I)),
]

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


def classify_event_subtype(*texts: str | None) -> EventSubtype:
    """Tag an event as election/cultural/technical/sports, defaulting to 'notice'."""
    blob = " ".join(t for t in texts if t)
    for subtype, pattern in _SUBTYPE_RULES:
        if pattern.search(blob):
            return subtype
    return "notice"


def normalize_date(text: str | None) -> str | None:
    """Extract the first date from text and return ISO 'YYYY-MM-DD' (or None)."""
    if not text:
        return None
    m = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", text)
    if m:
        return _safe_iso(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.search(r"\b(\d{1,2})[./](\d{1,2})[./](\d{4})\b", text)
    if m:
        return _safe_iso(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3})[a-z]*\.?,?\s+(\d{4})\b", text)
    if m and m.group(2).lower() in _MONTHS:
        return _safe_iso(int(m.group(3)), _MONTHS[m.group(2).lower()], int(m.group(1)))
    m = re.search(r"\b([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", text)
    if m and m.group(1).lower() in _MONTHS:
        return _safe_iso(int(m.group(3)), _MONTHS[m.group(1).lower()], int(m.group(2)))
    return None


def _safe_iso(year: int, month: int, day: int) -> str | None:
    try:
        return datetime(year, month, day).strftime("%Y-%m-%d")
    except ValueError:
        return None


def normalize_time(text: str | None) -> str | None:
    """Extract the first clock time from text and return 24-hour 'HH:MM' (or None)."""
    if not text:
        return None
    m = re.search(r"\b(\d{1,2}(?::\d{2})?\s*[AaPp]\.?[Mm]\.?)", text)
    if m:
        cleaned = m.group(1).upper().replace(".", "").replace(" ", "")
        if ":" not in cleaned:
            cleaned = re.sub(r"^(\d{1,2})", r"\1:00", cleaned)
        cleaned = re.sub(r"([AP]M)$", r" \1", cleaned)
        return normalize_time_24h(cleaned) if parse_time_to_minutes(cleaned) is not None else None
    m = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", text)
    if m:
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    return None
