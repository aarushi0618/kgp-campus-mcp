"""Tests for the deterministic scheduling domain, ICS export and schedule service."""
import sqlite3
from datetime import date, datetime
from pathlib import Path

import pytest

import kgp_mcp.infrastructure.cache as cache_mod
import kgp_mcp.infrastructure.database as db_mod
import kgp_mcp.services.planner_service as planner_mod
from kgp_mcp.domain.scheduling import (
    ScheduleItem,
    build_day_plan,
    classify_deadline_kind,
    classify_event_kind,
    detect_conflicts,
    find_free_gaps,
    merge_intervals,
    render_ics,
)
from kgp_mcp.services import schedule_service
from tests.test_planner import _create_temp_webhook_db

D = date(2026, 10, 26)  # a Monday


def _dt(hhmm: str, day: date = D) -> datetime:
    h, m = hhmm.split(":")
    return datetime(day.year, day.month, day.day, int(h), int(m))


def _item(title: str, start: str, end: str, kind: str = "registered_class", **kw) -> ScheduleItem:
    return ScheduleItem(title=title, start=_dt(start), end=_dt(end), kind=kind, **kw)


def test_24h_sorting_and_merge_intervals():
    merged = merge_intervals([(_dt("15:00"), _dt("15:55")), (_dt("08:00"), _dt("08:55")), (_dt("08:50"), _dt("09:30"))])
    assert merged == [(_dt("08:00"), _dt("09:30")), (_dt("15:00"), _dt("15:55"))]
    assert merge_intervals([]) == []


def test_find_free_gaps_merges_passing_time():
    items = [_item("A", "09:00", "10:00"), _item("B", "10:03", "11:00")]
    gaps = find_free_gaps(items, _dt("08:00"), _dt("12:00"), min_minutes=15, tolerance_minutes=5)
    assert gaps == [(_dt("08:00"), _dt("09:00")), (_dt("11:00"), _dt("12:00"))]
    # A 10-minute hole is too small for min_minutes=15
    small = [_item("A", "09:00", "10:00"), _item("B", "10:10", "11:00")]
    assert find_free_gaps(small, _dt("09:00"), _dt("11:00"), min_minutes=15, tolerance_minutes=5) == []


def test_conflict_priority_detection():
    exam = _item("Midsem", "10:00", "12:00", kind="exam")
    cls = _item("CH21202", "11:00", "11:55")
    meet = _item("KOSS GBM", "11:30", "12:30", kind="society_meeting")
    opt = _item("Hackathon", "11:45", "12:15", kind="optional_event")
    conflicts = detect_conflicts([opt, meet, cls, exam])
    pairs = {(c.winner.title, c.loser.title) for c in conflicts}
    assert ("Midsem", "CH21202") in pairs
    assert ("Midsem", "KOSS GBM") in pairs
    assert ("CH21202", "KOSS GBM") in pairs  # class > society meeting
    assert ("KOSS GBM", "Hackathon") in pairs  # society meeting > optional event
    overlap = next(c for c in conflicts if c.loser.title == "CH21202")
    assert overlap.overlap_minutes == 55
    # Back-to-back items do not conflict
    assert detect_conflicts([_item("A", "09:00", "10:00"), _item("B", "10:00", "11:00")]) == []


def test_priority_order_and_classifiers():
    assert _item("x", "9:00", "10:00", kind="exam").priority > _item("x", "9:00", "10:00", kind="class_test").priority
    assert _item("x", "9:00", "10:00", kind="class_test").priority > _item("x", "9:00", "10:00").priority
    assert _item("x", "9:00", "10:00").priority > _item("x", "9:00", "10:00", kind="society_meeting").priority
    assert _item("x", "9:00", "10:00", kind="society_meeting").priority > _item("x", "9:00", "10:00", kind="optional_event").priority
    assert classify_deadline_kind("Mid Semester Examination") == "exam"
    assert classify_deadline_kind("Quiz 2") == "class_test"
    assert classify_deadline_kind("Assignment 3") is None
    assert classify_event_kind("KOSS General Body Meeting") == "society_meeting"
    assert classify_event_kind("Hackathon") == "optional_event"


def test_build_day_plan():
    items = [_item("A", "10:00", "11:00"), _item("B", "10:30", "11:30", kind="exam"),
             ScheduleItem("Other day", _dt("10:00", date(2026, 10, 27)), _dt("11:00", date(2026, 10, 27)))]
    plan = build_day_plan(D, items)
    assert [i.title for i in plan.items] == ["A", "B"]
    assert len(plan.conflicts) == 1 and plan.conflicts[0].winner.title == "B"
    assert plan.free_gaps[0] == (_dt("08:00"), _dt("10:00"))


def _unfold(ics: str) -> list[str]:
    return ics.replace("\r\n ", "").split("\r\n")


def test_render_ics_is_valid_icalendar():
    long_desc = "Bring laptop, charger; and notes. " * 8
    items = [
        _item("Quiz, CH21202; Room", "10:00", "11:00", kind="class_test", location="NC314, Nalanda"),
        _item("Society talk", "17:00", "18:00", kind="optional_event", description=long_desc, confirmed=False),
    ]
    ics = render_ics(items, now=datetime(2026, 10, 1, 0, 0))

    assert ics.endswith("\r\n") and "\n" not in ics.replace("\r\n", "")
    for physical in ics.split("\r\n"):
        assert len(physical.encode("utf-8")) <= 75
    lines = _unfold(ics)
    assert lines[0] == "BEGIN:VCALENDAR" and lines[-2] == "END:VCALENDAR"
    assert "VERSION:2.0" in lines and any(ln.startswith("PRODID:") for ln in lines)
    assert lines.count("BEGIN:VEVENT") == lines.count("END:VEVENT") == 2
    # 10:00 IST == 04:30 UTC
    assert "DTSTART:20261026T043000Z" in lines and "DTEND:20261026T053000Z" in lines
    assert "SUMMARY:Quiz\\, CH21202\\; Room" in lines
    assert "LOCATION:NC314\\, Nalanda" in lines
    assert "STATUS:TENTATIVE" in lines and "STATUS:CONFIRMED" in lines
    uids = [ln for ln in lines if ln.startswith("UID:")]
    assert len(set(uids)) == 2
    assert any("Bring laptop\\, charger\\; and notes." in ln for ln in lines)


def test_class_items_expand_and_merge_contiguous():
    classes = [
        {"course_code": "CS21203", "course_name": "Algorithms", "day_of_week": "Monday",
         "start_time": "15:00", "end_time": "15:55", "location": "NC323"},
        {"course_code": "CS21203", "course_name": "Algorithms", "day_of_week": "Monday",
         "start_time": "16:00", "end_time": "16:55", "location": "NC323"},
        {"course_code": "MA20205", "course_name": "Prob", "day_of_week": "Tuesday",
         "start_time": "08:00 AM", "end_time": "08:55 AM", "location": "NR222"},
    ]
    items = schedule_service.class_items(classes, D, date(2026, 11, 1))
    mon = [i for i in items if i.start.date() == D]
    assert len(mon) == 1 and mon[0].start == _dt("15:00") and mon[0].end == _dt("16:55")
    tue = [i for i in items if i.start.date() == date(2026, 10, 27)]
    assert tue[0].start == _dt("08:00", date(2026, 10, 27))  # 12-hour input normalized
    assert len([i for i in items if i.start.date() == date(2026, 11, 2)]) == 0  # outside range


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", tmp_path / "campus.db")
    monkeypatch.setattr(db_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cache_mod, "DB_PATH", tmp_path / "cache.db")
    monkeypatch.setattr(cache_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(planner_mod, "WEBHOOK_SQLITE_PATH", tmp_path / "webhook.db")
    monkeypatch.delenv("ROLL_NUMBER", raising=False)
    return tmp_path


@pytest.mark.asyncio
async def test_export_schedule_ics_end_to_end(isolated: Path):
    db_mod.insert_classes_sync("25CH10025", [{
        "course_code": "CH21202", "course_name": "Mass Transfer I", "day_of_week": "Monday",
        "start_time": "10:00 AM", "end_time": "10:55 AM", "location": "NC314"}])
    _create_temp_webhook_db(
        isolated / "webhook.db",
        events=[("KOSS", "KOSS General Body Meeting", "2026-10-26", "17:00", "Vikramshila", "GBM")],
        deadlines=[("25CH10025", "CH21202", "Mid Semester Exam", "2026-10-27", "09:00", 5.0),
                   ("25CH10025", "CH21202", "Assignment 4", "2026-10-27", "23:59", 4.0)],
    )
    out_file = isolated / "out" / "schedule"  # extension is added automatically
    res = await schedule_service.export_schedule_ics("2026-10-26", "2026-10-27", str(out_file), "25ch10025")

    assert res["ok"] is True and res["events"] == 3  # assignment is not a timed block
    assert res["by_kind"] == {"registered_class": 1, "exam": 1, "society_meeting": 1}
    path = Path(res["path"])
    assert path.suffix == ".ics" and path.exists()
    raw = path.read_bytes().decode("utf-8")  # read_text() would translate CRLF
    assert "\r\n" in raw and raw.endswith("END:VCALENDAR\r\n")
    lines = _unfold(raw)
    assert lines.count("BEGIN:VEVENT") == 3
    assert "DTSTART:20261027T033000Z" in lines  # exam 09:00 IST


@pytest.mark.asyncio
async def test_export_schedule_ics_error_handling(isolated: Path):
    bad = await schedule_service.export_schedule_ics("26-10-2026", "2026-10-27", str(isolated / "x.ics"), "25CH10025")
    assert bad["ok"] is False and "YYYY-MM-DD" in bad["error"]
    rev = await schedule_service.export_schedule_ics("2026-10-28", "2026-10-27", str(isolated / "x.ics"), "25CH10025")
    assert rev["ok"] is False and "end_date" in rev["error"]
    huge = await schedule_service.export_schedule_ics("2020-01-01", "2026-10-27", str(isolated / "x.ics"), "25CH10025")
    assert huge["ok"] is False and "too large" in huge["error"]
    nouser = await schedule_service.export_schedule_ics("2026-10-26", "2026-10-27", str(isolated / "x.ics"))
    assert nouser["ok"] is False and "user_id" in nouser["error"]
    empty = await schedule_service.export_schedule_ics("2026-10-26", "2026-10-27", str(isolated / "x.ics"), "25CH10025")
    assert empty["ok"] is False and "erp_shadow_sync" in empty["error"]


def test_resolve_user_id_single_synced_user(isolated: Path, monkeypatch):
    assert schedule_service.resolve_user_id(None) is None
    db_mod.insert_classes_sync("25CH10025", [{"course_code": "A", "day_of_week": "Monday", "start_time": "08:00", "end_time": "08:55"}])
    assert schedule_service.resolve_user_id(None) == "25CH10025"
    monkeypatch.setenv("ROLL_NUMBER", "24ee1")
    assert schedule_service.resolve_user_id(None) == "24EE1"
    assert schedule_service.resolve_user_id(" 23me9 ") == "23ME9"


def test_gymkhana_cache_items_respect_timing_confirmation(isolated: Path):
    cache_mod.set_cache("gymkhana_events", [
        {"title": "Timed talk", "description": "", "metadata": {"event_date": "2026-10-26T14:00:00Z", "venue": "LH"}},
        {"title": "Date only", "description": "", "metadata": {"event_date": "2026-10-26"}},
        {"title": "Unconfirmed", "timing_confirmed": False, "metadata": {"event_date": "2026-10-26T09:00:00Z"}},
        {"title": "Out of range", "metadata": {"event_date": "2026-12-01T09:00:00Z"}},
    ])
    items = schedule_service.gymkhana_cache_items(D, D)
    assert [i.title for i in items] == ["Timed talk"]
    assert items[0].start == _dt("19:30")  # 14:00Z -> IST


def test_webhook_range_reader_ignores_missing_db(isolated: Path):
    assert schedule_service.load_webhook_range("25CH10025", D, D) == ([], [])
    with sqlite3.connect(isolated / "webhook.db") as conn:
        conn.execute("CREATE TABLE unrelated (x TEXT)")
    assert schedule_service.load_webhook_range("25CH10025", D, D) == ([], [])
