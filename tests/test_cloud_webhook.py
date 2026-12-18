"""Tests for cloud_webhook extractor normalization and local SQLite persistence."""
from pathlib import Path

import pytest

from cloud_webhook import database as cw_db
from cloud_webhook import extractor as cw_ext


def test_extractor_clean_and_normalize(monkeypatch):
    raw = '```json\n{"event_title": "Hackathon", "venue": "null"}\n```'
    assert cw_ext._clean_json_str(raw) == '{"event_title": "Hackathon", "venue": "null"}'

    cleaned_event = cw_ext._normalize_extracted({"event_title": "Hackathon", "venue": "null", "event_time": ""})
    assert cleaned_event["event_title"] == "Hackathon"
    assert cleaned_event["venue"] is None
    assert cleaned_event["event_time"] is None

    cleaned_dl = cw_ext._normalize_deadline(
        {"is_academic": "true", "title": "Quiz 1", "due_date": "2026-10-30", "urgency_weight": "3.5"}
    )
    assert cleaned_dl["is_academic"] is True
    assert cleaned_dl["due_time"] == "23:59"
    assert cleaned_dl["urgency_weight"] == 3.5

    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash")
    models = cw_ext._get_candidate_models()
    assert models[0] == "models/gemini-2.5-flash"


def test_webhook_time_and_date_normalization():
    assert cw_ext._to_24h("5 PM") == "17:00"
    assert cw_ext._to_24h("5:30 pm") == "17:30"
    assert cw_ext._to_24h("12 AM") == "00:00" and cw_ext._to_24h("12:15 PM") == "12:15"
    assert cw_ext._to_24h("17:00") == "17:00"
    assert cw_ext._to_24h("25:00") is None and cw_ext._to_24h("soon") is None and cw_ext._to_24h(None) is None
    assert cw_ext._valid_iso_date("2026-02-30") is None and cw_ext._valid_iso_date("31/12/2026") is None
    assert cw_ext._valid_iso_date("2026-12-31") == "2026-12-31"

    ev = cw_ext._normalize_extracted({"event_title": "Talk", "event_time": "6 PM", "event_date": "tomorrow"})
    assert ev["event_time"] == "18:00" and ev["event_date"] is None
    dl = cw_ext._normalize_deadline({"is_academic": True, "title": "Quiz", "due_date": "2026-11-02", "due_time": "11:59 PM"})
    assert dl["due_time"] == "23:59" and dl["due_date"] == "2026-11-02"
    assert cw_ext._normalize_deadline({"is_academic": True, "title": "Quiz", "due_date": "next week"})["due_date"] is None


@pytest.mark.asyncio
async def test_save_deadline_requires_due_date(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(cw_db, "LOCAL_SQLITE_PATH", tmp_path / "webhook.db")
    monkeypatch.setattr(cw_db, "DATABASE_URL", f"sqlite+aiosqlite:///{(tmp_path / 'webhook.db').as_posix()}")
    await cw_db.init_db()
    with pytest.raises(ValueError, match="due_date"):
        await cw_db.save_deadline("25CH10025", "email", {"title": "Quiz", "due_date": None})


@pytest.mark.asyncio
async def test_cloud_webhook_sqlite_fallback_persistence(tmp_path: Path, monkeypatch):
    temp_db = tmp_path / "webhook.db"
    monkeypatch.setattr(cw_db, "LOCAL_SQLITE_PATH", temp_db)
    monkeypatch.setattr(cw_db, "DATABASE_URL", f"sqlite+aiosqlite:///{temp_db.as_posix()}")

    await cw_db.init_db()
    ev = await cw_db.save_event(
        group_name="KOSS",
        raw_message="Workshop tomorrow at 5 PM",
        extracted_data={
            "event_title": "Linux Workshop",
            "event_date": "2026-10-30",
            "event_time": "17:00",
            "venue": "Vikramshila",
            "description": "Intro workshop",
        },
    )
    dl = await cw_db.save_deadline(
        user_id="25ch10025",
        raw_email="Assignment 3 due Oct 31",
        extracted_data={
            "is_academic": True,
            "course_code": "CH21202",
            "title": "Assignment 3",
            "due_date": "2026-10-31",
            "due_time": "23:59",
            "urgency_weight": 4.0,
        },
    )

    assert ev.event_title == "Linux Workshop"
    assert dl.user_id == "25CH10025"
    assert temp_db.exists()
