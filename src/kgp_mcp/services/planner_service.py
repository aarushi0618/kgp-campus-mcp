"""Planner & Timeline Fusion Service for KGP Campus Intelligence MCP.

Fuses:
1. Local SQLite ERP Timetable (`campus_cache.db` -> `user_classes`)
2. Cloud Supabase or Local SQLite Webhook Events (`whatsapp_events`)
3. Cloud Supabase or Local SQLite Academic Deadlines (`academic_deadlines`)
"""
import importlib.util
import logging
import math
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from kgp_mcp.domain.scheduling import build_day_plan
from kgp_mcp.infrastructure.database import ROOT_DIR, get_classes, parse_time_to_minutes
from kgp_mcp.infrastructure.osm_client import OSMClient
from kgp_mcp.services.schedule_service import class_items, deadline_items, webhook_event_items

logger = logging.getLogger(__name__)

WEBHOOK_SQLITE_PATH = ROOT_DIR / "cloud_webhook" / "webhook.db"

# Load .env from project root and cloud_webhook if present
for env_candidate in (ROOT_DIR / ".env", ROOT_DIR / "cloud_webhook" / ".env"):
    if env_candidate.exists():
        try:
            with open(env_candidate, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
        except Exception:
            pass

SYSTEM_DIRECTIVE_TEXT = (
    "SYSTEM DIRECTIVE: Analyze the gap between classes. If a deadline urgency is > 3.5, "
    "explicitly recommend skipping social events to study in the library. If urgency is low, "
    "recommend attending the campus events. Calculate exact free time blocks."
)

ELICITATION_DIRECTIVE_TEXT = (
    "SYSTEM DIRECTIVE: You must STOP and ask the user: "
    "'Are you able to focus where you are right now, or are you feeling distracted?' "
    "Wait for the user to reply, then call this tool again with the focus_level parameter."
)

_CAMPUS_LANDMARKS: dict[str, dict[str, float]] = {
    "nalanda": {"latitude": 22.3168, "longitude": 87.3166},
    "nalanda classroom complex": {"latitude": 22.3168, "longitude": 87.3166},
    "central library": {"latitude": 22.3196, "longitude": 87.3100},
    "library": {"latitude": 22.3196, "longitude": 87.3100},
    "main building": {"latitude": 22.3194, "longitude": 87.3099},
    "vikramshila": {"latitude": 22.3163, "longitude": 87.3119},
    "vikramshila complex": {"latitude": 22.3163, "longitude": 87.3119},
    "lecture hall complex": {"latitude": 22.3190, "longitude": 87.3110},
    "nehru museum": {"latitude": 22.3183, "longitude": 87.3112},
}


def _resolve_date_and_weekday(target_date: str) -> tuple[str, str]:
    """Resolve a target_date string ('2026-10-28', 'today', 'tomorrow', or 'Monday')
    into (iso_date_str 'YYYY-MM-DD', day_of_week 'Monday').
    """
    raw = (target_date or "").strip()
    now = datetime.now()

    if not raw or raw.lower() == "today":
        return now.strftime("%Y-%m-%d"), now.strftime("%A")

    if raw.lower() == "tomorrow":
        tmrw = now + timedelta(days=1)
        return tmrw.strftime("%Y-%m-%d"), tmrw.strftime("%A")

    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d", "%d/%m/%Y"):
        try:
            dt = datetime.strptime(raw, fmt)
            return dt.strftime("%Y-%m-%d"), dt.strftime("%A")
        except ValueError:
            continue

    weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    for idx, day_name in enumerate(weekdays):
        if raw.lower() == day_name.lower() or raw.lower() == day_name[:3].lower():
            days_ahead = (idx - now.weekday()) % 7
            target_dt = now + timedelta(days=days_ahead)
            return target_dt.strftime("%Y-%m-%d"), day_name

    return now.strftime("%Y-%m-%d"), now.strftime("%A")


def _parse_time_to_minutes(time_str: str | None) -> int | None:
    """Convert '08:00 AM' or '14:00' to minutes since midnight."""
    return parse_time_to_minutes(time_str)


def _minutes_to_time_str(minutes: int) -> str:
    """Format minutes since midnight into 'HH:MM AM/PM'."""
    hour = minutes // 60
    minute = minutes % 60
    period = "AM" if hour < 12 else "PM"
    disp_hour = hour
    if disp_hour == 0:
        disp_hour = 12
    elif disp_hour > 12:
        disp_hour -= 12
    return f"{disp_hour:02d}:{minute:02d} {period}"


def _calculate_free_time_blocks(classes: list[dict[str, Any]]) -> list[str]:
    """Calculate free time gaps between classes within the standard 08:00 AM - 05:55 PM campus day."""
    day_start = 8 * 60
    day_end = 17 * 60 + 55

    intervals: list[tuple[int, int]] = []
    for c in classes:
        s_min = _parse_time_to_minutes(str(c.get("start_time") or ""))
        e_min = _parse_time_to_minutes(str(c.get("end_time") or ""))
        if s_min is not None and e_min is not None and e_min > s_min:
            intervals.append((s_min, e_min))

    if not intervals:
        return ["08:00 AM - 05:55 PM (595 mins — Entire Academic Day Free)"]

    intervals.sort(key=lambda x: x[0])

    merged: list[tuple[int, int]] = [intervals[0]]
    for cur_s, cur_e in intervals[1:]:
        prev_s, prev_e = merged[-1]
        if cur_s <= prev_e + 5:
            merged[-1] = (prev_s, max(prev_e, cur_e))
        else:
            merged.append((cur_s, cur_e))

    free_blocks: list[str] = []
    cursor = day_start
    for s_min, e_min in merged:
        if s_min > cursor + 10:
            duration = s_min - cursor
            free_blocks.append(
                f"{_minutes_to_time_str(cursor)} - {_minutes_to_time_str(s_min)} ({duration} mins)"
            )
        cursor = max(cursor, e_min)

    if day_end > cursor + 10:
        duration = day_end - cursor
        free_blocks.append(
            f"{_minutes_to_time_str(cursor)} - {_minutes_to_time_str(day_end)} ({duration} mins)"
        )

    return free_blocks


def _fetch_local_webhook_data(
    user_id: str,
    iso_date: str,
    end_date_7d: str,
    db_path: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Query local SQLite webhook.db for WhatsApp events and academic deadlines."""
    target_db = db_path or WEBHOOK_SQLITE_PATH
    if not target_db.exists():
        raise FileNotFoundError(f"Local webhook DB not found at {target_db}")

    with sqlite3.connect(target_db) as conn:
        conn.row_factory = sqlite3.Row
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        events: list[dict[str, Any]] = []
        deadlines: list[dict[str, Any]] = []

        if "whatsapp_events" in tables:
            event_rows = conn.execute(
                """
                SELECT id, group_name, event_title, event_date, event_time, venue, description
                FROM whatsapp_events
                WHERE event_date = ?
                ORDER BY COALESCE(event_time, '99:99') ASC
                """,
                (iso_date,),
            ).fetchall()
            events = [dict(r) for r in event_rows]

        if "academic_deadlines" in tables:
            deadline_rows = conn.execute(
                """
                SELECT id, user_id, course_code, title, due_date, due_time, urgency_weight
                FROM academic_deadlines
                WHERE UPPER(user_id) = ? AND due_date >= ? AND due_date <= ?
                ORDER BY urgency_weight DESC, due_date ASC
                """,
                (user_id.upper(), iso_date, end_date_7d),
            ).fetchall()
            deadlines = [dict(r) for r in deadline_rows]

    return events, deadlines


async def _fetch_cloud_events_and_deadlines(
    user_id: str,
    iso_date: str,
    end_date_7d: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Query Supabase / Cloud PostgreSQL for WhatsAppEvent and AcademicDeadline."""
    supabase_url = os.getenv("SUPABASE_URL", "").strip()
    supabase_key = (
        os.getenv("SUPABASE_KEY", "").strip()
        or os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
        or os.getenv("SUPABASE_ANON_KEY", "").strip()
    )

    if supabase_url and supabase_key and importlib.util.find_spec("supabase") is not None:
        from supabase import create_client

        client = create_client(supabase_url, supabase_key)
        events_resp = (
            client.table("whatsapp_events")
            .select("*")
            .eq("event_date", iso_date)
            .execute()
        )
        deadlines_resp = (
            client.table("academic_deadlines")
            .select("*")
            .eq("user_id", user_id)
            .gte("due_date", iso_date)
            .lte("due_date", end_date_7d)
            .order("urgency_weight", desc=True)
            .execute()
        )
        return list(events_resp.data or []), list(deadlines_resp.data or [])

    db_url = (
        os.getenv("SUPABASE_DB_URL", "").strip()
        or os.getenv("DATABASE_URL", "").strip()
    )
    if (
        db_url
        and ("postgres://" in db_url or "postgresql" in db_url)
        and importlib.util.find_spec("asyncpg") is not None
    ):
        import asyncpg

        dsn = (
            db_url.replace("postgresql+asyncpg://", "postgresql://", 1)
            .replace("postgres://", "postgresql://", 1)
        )
        conn = await asyncpg.connect(dsn, timeout=10)
        try:
            event_rows = await conn.fetch(
                """
                SELECT id, group_name, event_title, event_date, event_time, venue, description
                FROM whatsapp_events
                WHERE event_date = $1
                ORDER BY event_time ASC NULLS LAST
                """,
                iso_date,
            )
            deadline_rows = await conn.fetch(
                """
                SELECT id, user_id, course_code, title, due_date, due_time, urgency_weight
                FROM academic_deadlines
                WHERE user_id = $1 AND due_date >= $2 AND due_date <= $3
                ORDER BY urgency_weight DESC, due_date ASC
                """,
                user_id,
                iso_date,
                end_date_7d,
            )
            return [dict(r) for r in event_rows], [dict(r) for r in deadline_rows]
        finally:
            await conn.close()

    raise RuntimeError("No reachable Supabase/PostgreSQL client configured.")


async def _load_events_and_deadlines(
    user_id: str,
    iso_date: str,
    end_date_7d: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """Load events and deadlines from cloud DB, falling back to local webhook.db."""
    try:
        events, deadlines = await _fetch_cloud_events_and_deadlines(user_id, iso_date, end_date_7d)
        return events, deadlines, "cloud"
    except Exception as cloud_err:
        logger.debug(f"Cloud feed unavailable ({cloud_err}); checking local webhook SQLite.")

    try:
        events, deadlines = _fetch_local_webhook_data(user_id, iso_date, end_date_7d)
        return events, deadlines, "local_sqlite"
    except Exception as local_err:
        logger.warning(f"Local webhook fallback unavailable: {local_err}")
        return [], [], "unavailable"


def _resolve_room_building(room: str | None) -> str:
    """Map an IIT KGP room code prefix to its campus building name."""
    if not room:
        return "classroom"
    r = room.strip().upper()
    if r.startswith(("NC", "NR")):
        return "Nalanda Classroom Complex"
    if r.startswith("V"):
        return "Vikramshila Complex"
    if r.startswith(("S", "F")):
        return "Main Building"
    if r.startswith("L"):
        return "Lecture Hall Complex"
    return room.strip()


def _haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate great-circle distance in meters between two WGS84 coordinates."""
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _lookup_coordinates(place: str | None, coords_map: dict[str, dict[str, float]]) -> dict[str, float] | None:
    """Resolve a hall or landmark name to {latitude, longitude}."""
    if not place:
        return None
    norm = OSMClient._normalize(place)
    if norm in coords_map:
        return coords_map[norm]
    for key, coords in coords_map.items():
        if norm in key or key in norm:
            return coords
    for key, coords in _CAMPUS_LANDMARKS.items():
        if key in norm or norm in key:
            return coords
    return None


async def _estimate_walk_advice(current_location: str | None, target_place: str | None) -> str | None:
    """Estimate walking distance and time between current_location and target_place."""
    if not current_location or not target_place:
        return None
    try:
        coords_map = await OSMClient().get_coordinates_map()
    except Exception:
        coords_map = {}

    src = _lookup_coordinates(current_location, coords_map)
    dst = _lookup_coordinates(target_place, coords_map)
    if not src or not dst:
        return None

    meters = _haversine_meters(src["latitude"], src["longitude"], dst["latitude"], dst["longitude"])
    walk_mins = max(1, round(meters / 80.0))
    return f"~{int(round(meters))} m (~{walk_mins} min walk from {current_location} to {target_place})"


def _classify_focus(focus_level: str | None) -> str:
    """Normalize focus_level into 'low', 'medium', 'high', or 'unspecified'."""
    if not focus_level or not focus_level.strip():
        return "unspecified"
    f = focus_level.strip().lower()
    if any(k in f for k in ("distract", "low", "tired", "exhaust", "burn", "poor", "sleep")):
        return "low"
    if any(k in f for k in ("medium", "moderate", "okay", "ok", "average", "meh")):
        return "medium"
    return "high"


async def smart_activity_planner(
    user_id: str,
    current_location: str | None = None,
    focus_level: str | None = None,
    target_date: str | None = None,
    current_time: str | None = None,
) -> str:
    """Dynamic activity and study planner reasoning over classes, deadlines, events, location, and focus."""
    user_clean = str(user_id or "").strip().upper()
    if not user_clean:
        return "Please provide your student Roll Number."

    iso_date, day_of_week = _resolve_date_and_weekday(target_date or "today")
    dt_obj = datetime.strptime(iso_date, "%Y-%m-%d")
    end_date_7d = (dt_obj + timedelta(days=7)).strftime("%Y-%m-%d")

    now = datetime.now()
    parsed_now = _parse_time_to_minutes(current_time) if current_time else None
    now_minutes = parsed_now if parsed_now is not None else (now.hour * 60 + now.minute)

    all_user_classes = await get_classes(user_clean)
    today_classes = [c for c in all_user_classes if c.get("day_of_week") == day_of_week]
    events, deadlines, feed_source = await _load_events_and_deadlines(user_clean, iso_date, end_date_7d)

    if not all_user_classes and not deadlines and not events:
        return (
            f"No synced timetable or deadline data found for `{user_clean}`. "
            "Please run `python erp_shadow_sync.py` in your terminal to sync your ERP timetable first."
        )

    free_blocks = _calculate_free_time_blocks(today_classes)

    ongoing_class: dict[str, Any] | None = None
    upcoming_class: dict[str, Any] | None = None
    upcoming_mins: int | None = None

    for c in today_classes:
        start_min = _parse_time_to_minutes(c.get("start_time"))
        end_min = _parse_time_to_minutes(c.get("end_time"))
        if start_min is None:
            continue
        effective_end = end_min if (end_min is not None and end_min > start_min) else (start_min + 55)
        if start_min <= now_minutes < effective_end:
            ongoing_class = c
            break
        diff = start_min - now_minutes
        if 0 < diff <= 120 and (upcoming_mins is None or diff < upcoming_mins):
            upcoming_class = c
            upcoming_mins = diff

    urgent_deadlines = [
        d for d in deadlines if float(d.get("urgency_weight") or 1.0) > 3.5
    ]
    imminent_urgent: list[dict[str, Any]] = []
    for d in urgent_deadlines:
        due_str = str(d.get("due_date") or "").strip()
        try:
            due_dt = datetime.strptime(due_str, "%Y-%m-%d")
            if 0 <= (due_dt - dt_obj).days <= 2:
                imminent_urgent.append(d)
        except ValueError:
            imminent_urgent.append(d)

    focus_bucket = _classify_focus(focus_level)

    # Hard-Stop Dynamic Elicitation when an immediate class or urgent deadline exists and focus is unknown
    if focus_bucket == "unspecified" and (ongoing_class or upcoming_class or imminent_urgent):
        return ELICITATION_DIRECTIVE_TEXT

    lines: list[str] = [f"### 🎯 Smart Study & Activity Recommendation for {user_clean}"]
    lines.append(f"- **Date**: `{iso_date}` ({day_of_week}) — {len(today_classes)} classes on schedule")
    if current_location:
        lines.append(f"- **Current Location**: {current_location}")
    if focus_level:
        lines.append(f"- **Focus State**: {focus_level.strip().title()}")
    if feed_source == "local_sqlite":
        lines.append("- **Events/Deadlines Source**: Local Webhook DB (`webhook.db`)")
    lines.append("")

    target_class = ongoing_class or upcoming_class
    if target_class:
        c_code = str(target_class.get("course_code") or "Unknown")
        c_name = str(target_class.get("course_name") or c_code)
        c_room = str(target_class.get("location") or "classroom")
        c_building = _resolve_room_building(c_room)
        c_start = str(target_class.get("start_time") or "")
        walk_note = await _estimate_walk_advice(current_location, c_building)

        if ongoing_class:
            lines.append(
                f"🔴 **Class In Progress**: `{c_code}` ({c_name}) started at **{c_start}** in **{c_room}** ({c_building})."
            )
        else:
            lines.append(
                f"⚠️ **Upcoming Class in {upcoming_mins} mins**: `{c_code}` ({c_name}) at **{c_start}** in **{c_room}** ({c_building})."
            )
        if walk_note:
            lines.append(f"  - 🚶 Travel estimate: {walk_note}")
        lines.append("")

    lines.append("**Free Time Windows (08:00 AM - 05:55 PM)**:")
    for block in free_blocks:
        lines.append(f"- 🟢 {block}")
    lines.append("")

    if urgent_deadlines:
        lines.append("🚨 **High-Urgency Deadlines (Urgency > 3.5)**:")
        for dl in urgent_deadlines:
            lines.append(
                f"- `{dl.get('due_date')} {dl.get('due_time') or '23:59'}` | "
                f"**{dl.get('title')}** (Urgency: {float(dl.get('urgency_weight') or 1.0):.1f})"
            )
        lines.append("")

    if events:
        lines.append(f"🎉 **Campus Events on `{iso_date}`**:")
        for ev in events:
            lines.append(
                f"- **{ev.get('event_time') or 'TBA'}** | **{ev.get('event_title')}** "
                f"(📍 {ev.get('venue') or 'TBA'})"
            )
        lines.append("")

    # Deterministic conflict detection (priority: exam/test > class > society meeting > optional event)
    plan_day = dt_obj.date()
    day_plan = build_day_plan(
        plan_day,
        class_items(today_classes, plan_day, plan_day)
        + deadline_items(deadlines)
        + webhook_event_items(events),
    )
    if day_plan.conflicts:
        lines.append("⚔️ **Schedule Conflicts (higher priority wins)**:")
        for cf in day_plan.conflicts:
            lines.append(
                f"- **{cf.winner.title}** ({cf.winner.kind}) overrides **{cf.loser.title}** ({cf.loser.kind}) "
                f"— {cf.overlap_minutes} min overlap "
                f"({cf.overlap_start:%H:%M}-{cf.overlap_end:%H:%M})"
            )
        lines.append("")

    # Tailored recommendation combining class proximity, deadline urgency, focus, and location
    if target_class:
        c_code = str(target_class.get("course_code") or "class")
        c_room = str(target_class.get("location") or "classroom")
        c_building = _resolve_room_building(c_room)

        if focus_bucket == "low":
            lines.append(
                f"💡 **Recommendation**: Since you're feeling distracted/low focus before `{c_code}`, "
                f"take a short reset walk toward **{c_building}** ({c_room}) and grab water. "
                "Avoid heavy deep work right now—just skim the key headings 10 minutes before class."
            )
        elif focus_bucket == "medium":
            lines.append(
                f"💡 **Recommendation**: With moderate focus before `{c_code}`, head toward **{c_building}** "
                f"early and do a light 15–20 minute review of past lecture notes or practice problems."
            )
        else:
            lines.append(
                f"💡 **Recommendation**: Strong focus! Head near **{c_building}** ({c_room}) and run a "
                f"focused Pomodoro review on `{c_code}` slides"
                + (
                    f" or chip away at **{urgent_deadlines[0].get('title')}**."
                    if urgent_deadlines
                    else "."
                )
            )
    elif urgent_deadlines:
        top_dl = urgent_deadlines[0]
        lib_walk = await _estimate_walk_advice(current_location, "Central Library")
        walk_clause = f" ({lib_walk})" if lib_walk else ""
        if focus_bucket == "low":
            lines.append(
                f"💡 **Recommendation**: You have an urgent deadline (**{top_dl.get('title')}**, urgency "
                f"{float(top_dl.get('urgency_weight') or 1.0):.1f}), so **skip social events today**. "
                f"Even with low focus, change scenery to **Central Library**{walk_clause} and break the task "
                "into one tiny 15-minute starter milestone."
            )
        else:
            lines.append(
                f"💡 **Recommendation**: Urgent deadline alert (**{top_dl.get('title')}**, urgency "
                f"{float(top_dl.get('urgency_weight') or 1.0):.1f})! **Skip non-essential social events today** "
                f"and lock in a 90-minute deep-work study block at **Central Library**{walk_clause}."
            )
    else:
        if events:
            top_ev = events[0]
            ev_desc = f"**{top_ev.get('event_title')}** at {top_ev.get('venue') or 'campus'} ({top_ev.get('event_time') or 'TBA'})"
            if focus_bucket == "low":
                lines.append(
                    f"💡 **Recommendation**: Urgency is low and you're feeling distracted—take a break and "
                    f"attend {ev_desc}, or recharge at Nehru Museum cafe."
                )
            elif focus_bucket == "unspecified":
                lines.append(
                    f"💡 **Recommendation**: No immediate class conflicts and deadline urgency is low. "
                    f"You can comfortably fit {ev_desc} into your schedule alongside light coursework review."
                )
            else:
                lines.append(
                    f"💡 **Recommendation**: Deadline urgency is low! Knock out a 60-minute study block first, "
                    f"then reward yourself by attending {ev_desc}."
                )
        elif focus_bucket == "low":
            lines.append(
                "💡 **Recommendation**: No immediate classes or urgent deadlines. Since focus is low, "
                "head to the Central Library or Nehru Museum cafe for a change of scenery and light revision."
            )
        elif focus_bucket == "medium":
            lines.append(
                "💡 **Recommendation**: Steady moderate focus with an open window—use a 45-minute block "
                "to organize notes and clear routine lab/tutorial prep."
            )
        elif focus_bucket == "unspecified":
            lines.append(
                "💡 **Recommendation**: No immediate classes or urgent deadlines detected. "
                "Use your next free block for balanced coursework review or society activities."
            )
        else:
            lines.append(
                "💡 **Recommendation**: Great focus state with no immediate class conflicts! "
                "Ideal window for a 90-minute deep work block on coursework or research in your department lab or Central Library."
            )

    return "\n".join(lines)


async def get_fused_daily_timeline(user_id: str, target_date: str) -> str:
    """Build a fused daily timeline combining local SQLite classes, cloud/local webhook events,
    and upcoming academic deadlines (next 7 days).
    """
    user_clean = str(user_id or "").strip().upper()
    if not user_clean:
        return "Please provide a valid student Roll Number (e.g., '25CH10025')."

    iso_date, day_of_week = _resolve_date_and_weekday(target_date)
    dt_obj = datetime.strptime(iso_date, "%Y-%m-%d")
    end_date_7d = (dt_obj + timedelta(days=7)).strftime("%Y-%m-%d")

    local_classes = await get_classes(user_clean, target_day=day_of_week)
    free_blocks = _calculate_free_time_blocks(local_classes)

    events, deadlines, feed_source = await _load_events_and_deadlines(
        user_id=user_clean,
        iso_date=iso_date,
        end_date_7d=end_date_7d,
    )

    lines: list[str] = [
        f"# 🗓️ Fused Daily Timeline for `{user_clean}`",
        f"**Target Date**: `{iso_date}` (**{day_of_week}**)",
        "",
    ]

    if feed_source == "unavailable":
        lines.append("> ⚠️ **Cloud data unavailable, showing local classes only.**")
        lines.append("")
    elif feed_source == "local_sqlite":
        lines.append("> ℹ️ **Cloud credentials not active; using local webhook database (`webhook.db`).**")
        lines.append("")

    lines.append(f"## 📚 Local Classes ({day_of_week})")
    if local_classes:
        for c in local_classes:
            code = c.get("course_code", "Unknown")
            name = c.get("course_name") or code
            start = c.get("start_time", "")
            end = c.get("end_time", "")
            room = c.get("location", "Not specified")
            lines.append(f"- **{start} - {end}** | `{code}` {name} | 📍 Room: **{room}**")
    else:
        lines.append(f"_No scheduled classes found for {user_clean} on {day_of_week}._")
    lines.append("")

    lines.append("## ⏳ Calculated Free Time Blocks (08:00 AM - 05:55 PM)")
    for block in free_blocks:
        lines.append(f"- 🟢 **{block}**")
    lines.append("")

    if feed_source != "unavailable":
        feed_label = "Local Webhook Feed" if feed_source == "local_sqlite" else "WhatsApp Cloud Feed"
        lines.append(f"## 🎉 Campus Events on `{iso_date}` ({feed_label})")
        if events:
            for ev in events:
                title = ev.get("event_title") or "Untitled Event"
                ev_time = ev.get("event_time") or "TBA"
                venue = ev.get("venue") or "TBA"
                grp = ev.get("group_name") or "Campus Group"
                desc = ev.get("description") or ""
                lines.append(
                    f"- **{ev_time}** | **{title}** (📍 {venue}) _[{grp}]_ — {desc}"
                )
        else:
            lines.append(f"_No campus events scheduled on {iso_date}._")
        lines.append("")

        lines.append(f"## 🚨 Upcoming Academic Deadlines (`{iso_date}` to `{end_date_7d}`)")
        if deadlines:
            for dl in deadlines:
                title = dl.get("title") or "Academic Task"
                code = dl.get("course_code") or "General"
                d_date = dl.get("due_date") or iso_date
                d_time = dl.get("due_time") or "23:59"
                urgency = float(dl.get("urgency_weight") or 1.0)
                badge = "🔴 HIGH URGENCY" if urgency > 3.5 else "🟡 NORMAL URGENCY"
                lines.append(
                    f"- **{d_date} {d_time}** | `[Urgency: {urgency:.1f} - {badge}]` "
                    f"`{code}` — **{title}**"
                )
        else:
            lines.append("_No academic deadlines due in the next 7 days._")
        lines.append("")

    lines.append(SYSTEM_DIRECTIVE_TEXT)
    return "\n".join(lines)
