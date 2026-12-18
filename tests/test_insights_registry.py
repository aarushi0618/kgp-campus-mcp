"""Tests for the ERP course store (FTS5), course insights, MCP registry, resources and tool behaviour."""
import json
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import kgp_mcp.infrastructure.cache as cache_mod
import kgp_mcp.infrastructure.database as db_mod
import kgp_mcp.server as server
import kgp_mcp.services.planner_service as planner_mod
from kgp_mcp.infrastructure import course_store
from kgp_mcp.models.campus_entity import CampusEntity
from kgp_mcp.services.insights_service import CAVEAT, get_course_insights
from tests.test_planner import _create_temp_webhook_db

SAMPLES = Path(__file__).resolve().parent.parent / "samples"

COURSES = [
    {"course_code": "CH21202", "title": "Mass Transfer I", "department": "CH", "credits": "3", "ltp": "3-0-0",
     "professor": "Prof. A. Sharma, Prof. X. Roy", "semester": "Autumn 2026", "timetable_slots": "A1,B2", "room": "NC314"},
    {"course_code": "CS21203", "title": "Algorithms - I", "department": "CS", "credits": "4", "ltp": "3-1-0",
     "professor": "Prof. R. Sen", "semester": "Autumn 2026", "timetable_slots": "C3", "room": "NC323"},
    {"course_code": "MA20205", "title": "Probability and Statistics", "department": "MA", "credits": "3",
     "professor": "Prof. S. Roy", "semester": "Autumn 2026", "timetable_slots": "D4", "room": "NR222"},
]


@pytest.fixture
def store(tmp_path: Path) -> Path:
    path = tmp_path / "store.db"
    assert course_store.upsert_courses(COURSES, path) == 3
    return path


def test_course_store_crud_and_fts5(store: Path):
    c = course_store.get_course("ch21202", store)
    assert c and c["credits"] == "3" and c["ltp"] == "3-0-0" and c["room"] == "NC314" and c["timetable_slots"] == "A1,B2"
    assert course_store.get_course("ZZ99999", store) is None

    assert [r["course_code"] for r in course_store.search_courses_fts("mass", db_path=store)] == ["CH21202"]
    assert [r["course_code"] for r in course_store.search_courses_fts("algo", db_path=store)] == ["CS21203"]  # prefix
    assert {r["course_code"] for r in course_store.search_courses_fts("roy", db_path=store)} == {"CH21202", "MA20205"}  # professor
    assert course_store.search_courses_fts("", db_path=store) == []
    assert course_store.search_courses_fts('"; DROP TABLE erp_courses; --', db_path=store) == []  # injection-safe
    assert course_store.get_course("CH21202", store)  # table survived

    # Upsert replaces and re-indexes
    course_store.upsert_courses([{**COURSES[0], "title": "Mass Transfer II"}], store)
    assert course_store.search_courses_fts("mass", db_path=store)[0]["title"] == "Mass Transfer II"
    assert course_store.upsert_courses([{"course_code": "", "title": "x"}], store) == 0


def test_course_store_loads_erp_json(tmp_path: Path):
    src = tmp_path / "erp.json"
    src.write_text(json.dumps({"department_timetables": [
        {"subject_code": "CH21202", "subject_name": "MASS TRANSFER I", "department": "CH", "professors": "A, B",
         "slot": "A1", "credits": "3", "room": "NC314"}]}), encoding="utf-8")
    db = tmp_path / "s.db"
    assert course_store.load_from_erp_json(src, db) == 1
    assert course_store.get_course("CH21202", db)["title"] == "Mass Transfer I"  # type: ignore[index]
    assert course_store.load_from_erp_json(tmp_path / "nope.json", db) == 0


@pytest.mark.asyncio
async def test_course_insights_joins_erp_and_kronos(store: Path, tmp_path: Path):
    res = await get_course_insights("ch21202", kronos_path=SAMPLES / "kronos_grades.json", store_path=store,
                                    erp_json_path=tmp_path / "none.json")
    assert res["ok"] is True and res["course_code"] == "CH21202"
    assert res["erp"]["credits"] == "3" and res["erp"]["room"] == "NC314" and "Sharma" in res["erp"]["professor"]
    assert res["erp_source"].startswith("course_store")
    assert len(res["grade_history"]) == 2
    latest = res["grade_history"][0]
    assert latest["semester"] == "Autumn 2024" and latest["same_professor_as_current"] is True
    assert res["grade_history"][1]["same_professor_as_current"] is False
    assert res["pooled_stats"]["total_students"] == 240 and res["pooled_stats"]["pass_rate"] == pytest.approx(97.1)
    assert res["data_source"] and res["caveat"] == CAVEAT
    assert "self-reported" in res["caveat"] and "current professor" in res["caveat"]
    assert res["warnings"] == []


@pytest.mark.asyncio
async def test_course_insights_partial_and_missing(store: Path, tmp_path: Path):
    only_grades = await get_course_insights("CS21203", SAMPLES / "kronos_grades.json", tmp_path / "empty.db", tmp_path / "none.json")
    assert only_grades["ok"] and only_grades["erp"] is None
    assert any("No ERP course details" in w for w in only_grades["warnings"])

    only_erp = await get_course_insights("MA20205", tmp_path / "none.json", store, tmp_path / "none.json")
    assert only_erp["ok"] and only_erp["erp"]["title"] == "Probability and Statistics"
    assert only_erp["grade_history"] == [] and any("No grade-distribution" in w for w in only_erp["warnings"])
    assert only_erp["caveat"] == CAVEAT

    missing = await get_course_insights("ZZ99999", SAMPLES / "kronos_grades.json", store, tmp_path / "none.json")
    assert missing["ok"] is False and "ZZ99999" in missing["error"] and missing["caveat"] == CAVEAT
    assert (await get_course_insights("  "))["ok"] is False


@pytest.mark.asyncio
async def test_get_course_insights_tool_wrapper_never_raises():
    with patch("kgp_mcp.server._get_course_insights", new=AsyncMock(side_effect=RuntimeError("boom"))):
        res = await server.get_course_insights("CH21202")
    assert res == {"ok": False, "course_code": "CH21202", "error": "boom"}


# ------------------------------------------------------------------ registry / schemas
EXPECTED_TOOLS = {
    "search_courses", "get_academic_calendar", "find_events", "find_gymkhana_events", "search_locations", "get_hall_info",
    "search_all", "get_course_insights", "smart_activity_planner", "export_schedule_ics", "find_free_time",
    "get_user_schedule", "get_fused_daily_timeline", "get_erp_timetable", "search_faculty", "find_societies",
    "get_technology_committee", "get_hall_of_fame", "get_election_info", "get_gc_results", "ping",
}


@pytest.mark.asyncio
async def test_registry_tools_resources_prompts_and_schemas():
    tools = {t.name: t for t in await server.mcp.list_tools()}
    assert EXPECTED_TOOLS <= set(tools)
    for name, tool in tools.items():
        schema = tool.input_schema
        assert schema["type"] == "object", name
        assert isinstance(schema.get("properties", {}), dict), name
    assert set(tools["export_schedule_ics"].input_schema["required"]) == {"start_date", "end_date", "output_path"}
    assert tools["get_course_insights"].input_schema["required"] == ["course_code"]
    assert '"election"' in json.dumps(tools["find_events"].input_schema)  # subtype enum is advertised

    assert {str(r.uri) for r in await server.mcp.list_resources()} >= {
        "kgp://academic/calendar/current", "kgp://locations/directory"}
    assert {str(t.uri_template) for t in await server.mcp.list_resource_templates()} >= {
        "kgp://halls/{hall_name}/profile", "kgp://courses/{course_code}"}
    prompts = {p.name for p in await server.mcp.list_prompts()}
    assert {"find_free_time", "plan_my_day"} <= prompts


def test_prompts_direct_tools_not_llm_math():
    text = server.find_free_time_prompt("25CH10025", "tomorrow", 45)
    assert "find_free_time" in text and "45" in text and "Do NOT compute times" in text
    plan = server.plan_my_day_prompt("25CH10025")
    assert "smart_activity_planner" in plan and "export_schedule_ics" in plan


def _hall(name: str, kind: str = "hostel") -> CampusEntity:
    return CampusEntity(id=f"location:{name.lower().replace(' ', '_')}", entity_type="location", title=name,
                        source_url="x", metadata={"facility_type": kind, "warden": "Prof. Z"})


@pytest.mark.asyncio
async def test_hall_tool_and_resources():
    halls = [_hall("Nehru Hall of Residence"), _hall("Azad Hall of Residence"), _hall("Main Building", "academic")]
    with patch("kgp_mcp.server._get_cached_entities", new=AsyncMock(return_value=halls)):
        info = await server.get_hall_info("nehru")
        assert [h.title for h in info] == ["Nehru Hall of Residence"]
        assert (await server.get_hall_info("nowhere"))[0].title == "No Results"
        profile = json.loads(await server.hall_profile_resource("Azad"))
        assert profile[0]["title"] == "Azad Hall of Residence" and profile[0]["metadata"]["warden"] == "Prof. Z"
    with patch("kgp_mcp.server.search_locations", new=AsyncMock(return_value=halls[:1])):
        assert json.loads(await server.locations_resource())[0]["id"] == "location:nehru_hall_of_residence"
    with patch("kgp_mcp.server.get_academic_calendar", new=AsyncMock(return_value=[
            CampusEntity(id="err", entity_type="notice", title="No Results", source_url="none")])):
        assert json.loads(await server.calendar_resource()) == []  # sentinel entities never leak into resources
    with patch("kgp_mcp.server.get_course_insights", new=AsyncMock(return_value={"ok": True, "course_code": "CH21202"})):
        assert json.loads(await server.course_resource("CH21202"))["course_code"] == "CH21202"


@pytest.mark.asyncio
async def test_find_events_filters_by_subtype_and_confirmation():
    def ev(i: str, title: str, subtype: str, confirmed: bool, date: str) -> CampusEntity:
        return CampusEntity(id=i, entity_type="event", title=title, source_url="x", timing_confirmed=confirmed,
                            metadata={"subtype": subtype, "event_date": date})

    events = [ev("1", "Senate Election", "election", True, "2026-12-10"),
              ev("2", "Dance Night", "cultural", False, "2026-11-01"),
              ev("3", "Hackathon", "technical", True, "2026-11-12")]
    with patch("kgp_mcp.server._get_cached_entities", new=AsyncMock(return_value=events)):
        assert [e.id for e in await server.find_events()] == ["1", "3", "2"]  # newest first
        assert [e.id for e in await server.find_events(subtype="election")] == ["1"]
        assert [e.id for e in await server.find_events(confirmed_only=True)] == ["1", "3"]
        assert [e.id for e in await server.find_events(query="dance")] == ["2"]
        assert (await server.find_events(subtype="sports"))[0].title == "No Results"
    with patch("kgp_mcp.server._get_cached_entities", new=AsyncMock(side_effect=RuntimeError("down"))):
        assert (await server.find_events())[0].title == "Tool Error"


@pytest.mark.asyncio
async def test_search_all_warns_on_partial_failure():
    course = CampusEntity(id="course:cs1", entity_type="course", title="PDS", source_url="x")
    with patch("kgp_mcp.server.search_courses", new=AsyncMock(return_value=[course])), \
         patch("kgp_mcp.server.get_erp_timetable", new=AsyncMock(return_value=[])), \
         patch("kgp_mcp.server.find_gymkhana_events", new=AsyncMock(side_effect=RuntimeError("API Down"))), \
         patch("kgp_mcp.server.search_locations", new=AsyncMock(return_value=[])), \
         patch("kgp_mcp.server.find_societies", new=AsyncMock(return_value=[])):
        res = await server.search_all("pds")
    assert len(res["results"]["academic"]) == 1 and "events" not in res["results"]
    assert res["errors"] == [{"source": "events", "error": "API Down"}]
    assert len(res["warnings"]) == 1 and "events" in res["warnings"][0] and "partial results" in res["warnings"][0]

    with patch("kgp_mcp.server.search_courses", new=AsyncMock(return_value=[course])), \
         patch("kgp_mcp.server.get_erp_timetable", new=AsyncMock(return_value=[])), \
         patch("kgp_mcp.server.find_gymkhana_events", new=AsyncMock(return_value=[])), \
         patch("kgp_mcp.server.search_locations", new=AsyncMock(return_value=[])), \
         patch("kgp_mcp.server.find_societies", new=AsyncMock(return_value=[])):
        clean = await server.search_all("pds")
    assert clean["errors"] == [] and clean["warnings"] == []


# ------------------------------------------------------------------ DB migration / planner / tools
def test_legacy_12h_rows_are_migrated_to_24h_idempotently(tmp_path: Path, monkeypatch):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE user_classes (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL,
            course_code TEXT NOT NULL, course_name TEXT, day_of_week TEXT NOT NULL, start_time TEXT NOT NULL,
            end_time TEXT NOT NULL, location TEXT)""")
        for code, s, e in [("CS21203", "03:00 PM", "03:55 PM"), ("MA20205", "08:00 AM", "08:55 AM"), ("XX00000", "12:30 PM", "01:25 PM")]:
            conn.execute("INSERT INTO user_classes (user_id, course_code, course_name, day_of_week, start_time, end_time, location)"
                         " VALUES ('U1', ?, '', 'Monday', ?, ?, 'R')", (code, s, e))
    monkeypatch.setattr(db_mod, "DB_PATH", path)
    monkeypatch.setattr(db_mod, "DATA_DIR", tmp_path)

    db_mod.init_db_sync()
    db_mod.init_db_sync()  # idempotent
    rows = db_mod.get_classes_sync("U1")
    assert [(r["start_time"], r["end_time"]) for r in rows] == [("08:00", "08:55"), ("12:30", "13:25"), ("15:00", "15:55")]
    assert db_mod.normalize_time_24h("12:00 AM") == "00:00" and db_mod.normalize_time_24h("garbage") == "garbage"


@pytest.mark.asyncio
async def test_find_free_time_tool_is_deterministic(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", tmp_path / "c.db")
    monkeypatch.setattr(db_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cache_mod, "DB_PATH", tmp_path / "cache.db")
    monkeypatch.setattr(cache_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(planner_mod, "WEBHOOK_SQLITE_PATH", tmp_path / "w.db")
    db_mod.insert_classes_sync("25CH10025", [{"course_code": "CH21202", "course_name": "MT", "day_of_week": "Monday",
                                              "start_time": "10:00 AM", "end_time": "10:55 AM", "location": "NC314"}])
    res = await server.find_free_time("25CH10025", "2026-10-26", 30)
    assert res["ok"] and res["weekday"] == "Monday" and res["conflicts"] == []
    assert res["free_gaps"] == [{"start": "08:00", "end": "10:00", "minutes": 120},
                                {"start": "10:55", "end": "17:55", "minutes": 420}]
    assert res["items"] == [{"title": "CH21202 MT", "kind": "registered_class", "start": "10:00", "end": "10:55"}]
    # With exactly one synced user the roll number is inferred; with none it is a structured error
    assert (await server.find_free_time(None, "2026-10-26"))["user_id"] == "25CH10025"
    monkeypatch.setattr(db_mod, "DB_PATH", tmp_path / "empty.db")
    monkeypatch.delenv("ROLL_NUMBER", raising=False)
    assert (await server.find_free_time(None))["ok"] is False


@pytest.mark.asyncio
async def test_planner_reports_priority_conflicts(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", tmp_path / "c.db")
    monkeypatch.setattr(db_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(planner_mod, "WEBHOOK_SQLITE_PATH", tmp_path / "w.db")
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db_mod.insert_classes_sync("25CH10025", [{"course_code": "CH21202", "course_name": "Mass Transfer I",
                                              "day_of_week": "Monday", "start_time": "10:00", "end_time": "10:55",
                                              "location": "NC314"}])
    _create_temp_webhook_db(tmp_path / "w.db", deadlines=[("25CH10025", "CH21202", "Mid Semester Exam", "2026-10-26", "10:30", 5.0)])
    out = await planner_mod.smart_activity_planner("25CH10025", focus_level="high", target_date="2026-10-26", current_time="08:00 AM")
    assert "Schedule Conflicts" in out
    assert "overrides" in out and "(exam)" in out and "25 min overlap" in out and "10:30-10:55" in out
