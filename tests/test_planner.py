"""Tests for smart_activity_planner and get_fused_daily_timeline."""
import sqlite3
from pathlib import Path

import pytest

import kgp_mcp.infrastructure.database as db_mod
import kgp_mcp.services.planner_service as planner_mod


def _create_temp_webhook_db(
    path: Path,
    events: list[tuple[str, str, str, str, str, str]] | None = None,
    deadlines: list[tuple[str, str, str, str, str, float]] | None = None,
) -> None:
    if path.exists():
        path.unlink()
    with sqlite3.connect(path) as conn:
        conn.execute("""
            CREATE TABLE whatsapp_events (
                id TEXT PRIMARY KEY,
                group_name TEXT NOT NULL,
                raw_message TEXT NOT NULL,
                event_title TEXT,
                event_date TEXT,
                event_time TEXT,
                venue TEXT,
                description TEXT,
                extracted_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE academic_deadlines (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                course_code TEXT,
                title TEXT NOT NULL,
                due_date TEXT NOT NULL,
                due_time TEXT NOT NULL,
                urgency_weight REAL NOT NULL,
                raw_email TEXT NOT NULL,
                created_at TEXT
            )
        """)
        for idx, ev in enumerate(events or []):
            conn.execute(
                """
                INSERT INTO whatsapp_events (
                    id, group_name, raw_message, event_title, event_date, event_time, venue, description, extracted_at
                ) VALUES (?, ?, 'msg', ?, ?, ?, ?, ?, '2026-10-30T00:00:00Z')
                """,
                (f"ev-{idx}", *ev),
            )
        for idx, dl in enumerate(deadlines or []):
            conn.execute(
                """
                INSERT INTO academic_deadlines (
                    id, user_id, course_code, title, due_date, due_time, urgency_weight, raw_email, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'email', '2026-10-30T00:00:00Z')
                """,
                (f"dl-{idx}", *dl),
            )
        conn.commit()


def test_resolve_date_and_free_blocks():
    iso, day = planner_mod._resolve_date_and_weekday("2026-10-26")
    assert iso == "2026-10-26"
    assert day == "Monday"

    blocks = planner_mod._calculate_free_time_blocks(
        [
            {"start_time": "08:00 AM", "end_time": "08:55 AM"},
            {"start_time": "09:00 AM", "end_time": "09:55 AM"},
            {"start_time": "02:00 PM", "end_time": "02:55 PM"},
        ]
    )
    assert any("09:55 AM - 02:00 PM (245 mins)" in b for b in blocks)
    assert any("02:55 PM - 05:55 PM (180 mins)" in b for b in blocks)


@pytest.mark.asyncio
async def test_get_fused_daily_timeline_with_local_webhook(tmp_path: Path, monkeypatch):
    campus_db = tmp_path / "campus.db"
    webhook_db = tmp_path / "webhook.db"
    monkeypatch.setattr(db_mod, "DB_PATH", campus_db)
    monkeypatch.setattr(db_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(planner_mod, "WEBHOOK_SQLITE_PATH", webhook_db)
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_KEY", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_DB_URL", raising=False)

    db_mod.insert_classes_sync(
        "25CH10025",
        [
            {
                "course_code": "CH21202",
                "course_name": "Mass Transfer I",
                "day_of_week": "Monday",
                "start_time": "10:00 AM",
                "end_time": "10:55 AM",
                "location": "NC314",
            }
        ],
    )
    _create_temp_webhook_db(
        webhook_db,
        events=[("KOSS", "Linux Workshop", "2026-10-26", "17:00", "Vikramshila", "Hands-on session")],
        deadlines=[("25CH10025", "CH21202", "Midterm Exam", "2026-10-27", "09:00", 5.0)],
    )

    out = await planner_mod.get_fused_daily_timeline("25CH10025", "2026-10-26")
    assert "Mass Transfer I" in out
    assert "Linux Workshop" in out
    assert "Midterm Exam" in out
    assert "HIGH URGENCY" in out
    assert planner_mod.SYSTEM_DIRECTIVE_TEXT in out


@pytest.mark.asyncio
async def test_get_fused_daily_timeline_unavailable_fallback(tmp_path: Path, monkeypatch):
    campus_db = tmp_path / "campus.db"
    monkeypatch.setattr(db_mod, "DB_PATH", campus_db)
    monkeypatch.setattr(db_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(planner_mod, "WEBHOOK_SQLITE_PATH", tmp_path / "missing.db")
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    out = await planner_mod.get_fused_daily_timeline("25CH10025", "2026-10-26")
    assert "Cloud data unavailable, showing local classes only." in out
    assert planner_mod.SYSTEM_DIRECTIVE_TEXT in out


@pytest.mark.asyncio
async def test_smart_activity_planner_scenarios(tmp_path: Path, monkeypatch):
    campus_db = tmp_path / "campus.db"
    webhook_db = tmp_path / "webhook.db"
    monkeypatch.setattr(db_mod, "DB_PATH", campus_db)
    monkeypatch.setattr(db_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(planner_mod, "WEBHOOK_SQLITE_PATH", webhook_db)
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    # 1. Empty user_id
    assert "Roll Number" in await planner_mod.smart_activity_planner("")

    # 2. Unsynced user
    unsynced = await planner_mod.smart_activity_planner("25CH99999", target_date="2026-10-26")
    assert "erp_shadow_sync.py" in unsynced

    # Populate classes for Monday (2026-10-26)
    db_mod.insert_classes_sync(
        "25CH10025",
        [
            {
                "course_code": "CH21202",
                "course_name": "Mass Transfer I",
                "day_of_week": "Monday",
                "start_time": "10:00 AM",
                "end_time": "10:55 AM",
                "location": "NC314",
            },
            {
                "course_code": "CS21203",
                "course_name": "Algorithms - I",
                "day_of_week": "Monday",
                "start_time": "03:00 PM",
                "end_time": "03:55 PM",
                "location": "NC323",
            },
        ],
    )
    _create_temp_webhook_db(
        webhook_db,
        events=[("KodeinKGP", "Web3 Hackathon", "2026-10-26", "17:00", "Vikramshila", "Hackathon")],
        deadlines=[("25CH10025", "CH21202", "Mass Transfer Quiz", "2026-10-27", "10:00", 5.0)],
    )

    # 3. Upcoming class within 120m + focus_level=None -> hard stop elicitation
    elicit = await planner_mod.smart_activity_planner(
        "25CH10025",
        current_location="Nehru Hall",
        focus_level=None,
        target_date="2026-10-26",
        current_time="09:15 AM",
    )
    assert elicit == planner_mod.ELICITATION_DIRECTIVE_TEXT

    # 4. Ongoing class + low focus + location walking guidance
    ongoing_low = await planner_mod.smart_activity_planner(
        "25CH10025",
        current_location="Nehru Hall",
        focus_level="distracted",
        target_date="2026-10-26",
        current_time="10:15 AM",
    )
    assert "Class In Progress" in ongoing_low
    assert "Nalanda Classroom Complex" in ongoing_low
    assert "min walk" in ongoing_low
    assert "distracted/low focus" in ongoing_low

    # 5. Upcoming class + medium focus
    upcoming_med = await planner_mod.smart_activity_planner(
        "25CH10025",
        current_location="Nehru Hall",
        focus_level="moderate",
        target_date="2026-10-26",
        current_time="09:30 AM",
    )
    assert "Upcoming Class in 30 mins" in upcoming_med
    assert "moderate focus" in upcoming_med

    # 6. No upcoming class + imminent urgent deadline + focus_level=None -> hard stop elicitation
    elicit_dl = await planner_mod.smart_activity_planner(
        "25CH10025",
        current_location="Nehru Hall",
        focus_level=None,
        target_date="2026-10-26",
        current_time="11:30 AM",
    )
    assert elicit_dl == planner_mod.ELICITATION_DIRECTIVE_TEXT

    # 7. No upcoming class + urgent deadline + high focus -> skip social events
    urgent_high = await planner_mod.smart_activity_planner(
        "25CH10025",
        current_location="Nehru Hall",
        focus_level="high",
        target_date="2026-10-26",
        current_time="11:30 AM",
    )
    assert "Skip non-essential social events" in urgent_high
    assert "Central Library" in urgent_high

    # 8. Low urgency + campus event + focus_level=None -> neutral recommendation (not "Excellent focus")
    _create_temp_webhook_db(
        webhook_db,
        events=[("KodeinKGP", "Web3 Hackathon", "2026-10-26", "17:00", "Vikramshila", "Hackathon")],
        deadlines=[("25CH10025", "CH21202", "Reading Note", "2026-10-30", "10:00", 1.5)],
    )
    neutral = await planner_mod.smart_activity_planner(
        "25CH10025",
        current_location="Nehru Hall",
        focus_level=None,
        target_date="2026-10-26",
        current_time="11:30 AM",
    )
    assert "Web3 Hackathon" in neutral
    assert "Excellent focus state" not in neutral
