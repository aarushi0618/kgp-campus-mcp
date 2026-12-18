"""Tests for MCP tools, adapter offline fallbacks, and SQLite caching."""
import os
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import kgp_mcp.infrastructure.cache as cache_mod
import kgp_mcp.infrastructure.database as db_mod
from kgp_mcp.adapters.calendar_adapter import CalendarAdapter
from kgp_mcp.adapters.location_adapter import LocationAdapter
from kgp_mcp.infrastructure.osm_client import OSMClient
from kgp_mcp.models.campus_entity import CampusEntity
from kgp_mcp.server import (
    get_academic_calendar,
    get_user_schedule,
    search_all,
    search_faculty,
)


@pytest.mark.asyncio
async def test_search_faculty_strict_department_and_noise_filter():
    mock_entities = [
        CampusEntity(
            id="faculty:announcements_se",
            entity_type="faculty",
            title="Announcements",
            description="Email: Not found",
            source_url="https://www.iitkgp.ac.in/department/SE",
            metadata={"department_code": "SE", "department_name": "Safety Engineering"},
        ),
        CampusEntity(
            id="faculty:alice_cs",
            entity_type="faculty",
            title="Prof. Alice",
            description="Email: alice@cse.iitkgp.ac.in | Research: ML",
            source_url="https://www.iitkgp.ac.in/department/CS",
            metadata={"department_code": "CS", "department_name": "Computer Science", "research_area": "ML"},
        ),
        CampusEntity(
            id="faculty:bob_ma",
            entity_type="faculty",
            title="Prof. Bob",
            description="Email: bob@maths.iitkgp.ac.in | Research: Algebra",
            source_url="https://www.iitkgp.ac.in/department/MA",
            metadata={"department_code": "MA", "department_name": "Mathematics", "research_area": "Algebra"},
        ),
    ]

    with patch("kgp_mcp.server._get_cached_entities", new=AsyncMock(return_value=mock_entities)):
        cs_results = await search_faculty(department="CS")
        assert [e.title for e in cs_results] == ["Prof. Alice"]

        all_results = await search_faculty()
        assert "Announcements" not in [e.title for e in all_results]


@pytest.mark.asyncio
async def test_location_adapter_offline_fallback():
    adapter = LocationAdapter(url="https://invalid.example.test", osm_client=OSMClient())
    with patch.object(adapter, "fetch", new=AsyncMock(side_effect=RuntimeError("Offline"))):
        entities = await adapter.get_entities()

    assert len(entities) >= 20
    assert any("Nehru" in e.title for e in entities)
    assert all(e.source_url == "local:hall_coordinates.json" for e in entities)


@pytest.mark.asyncio
async def test_calendar_adapter_local_pdf_fallback_and_category_filter(tmp_path: Path):
    fake_pdf = tmp_path / "cal.pdf"
    fake_pdf.write_bytes(b"%PDF-1.4 dummy")
    adapter = CalendarAdapter(url="https://invalid.example.test", local_pdf_path=fake_pdf)

    class _FakePage:
        def extract_tables(self):
            return []

        def extract_text(self):
            return (
                "1MID-SPRING SEMESTER EXAMINATION22.02.2027Monday\n"
                "2Republic Day Holiday26.01.2027Tuesday\n"
            )

    class _FakePDF:
        pages = [_FakePage()]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    with (
        patch.object(adapter, "fetch", new=AsyncMock(side_effect=RuntimeError("Offline"))),
        patch("kgp_mcp.adapters.calendar_adapter.pdfplumber.open", side_effect=lambda buf: _FakePDF()),
    ):
        entities = await adapter.get_entities()

    assert len(entities) == 2

    with patch("kgp_mcp.server._get_cached_entities", new=AsyncMock(return_value=entities)):
        filtered = await get_academic_calendar(academic_year="2026-27", category="holiday")
        assert len(filtered) == 1
        assert "Republic Day" in filtered[0].title


@pytest.mark.asyncio
async def test_get_user_schedule_chronological_and_empty(tmp_path: Path, monkeypatch):
    test_db = tmp_path / "campus.db"
    monkeypatch.setattr(db_mod, "DB_PATH", test_db)
    monkeypatch.setattr(db_mod, "DATA_DIR", tmp_path)

    empty_msg = await get_user_schedule("25CH00000")
    assert "erp_shadow_sync.py" in empty_msg

    db_mod.insert_classes_sync(
        "25CH10025",
        [
            {
                "course_code": "CS21203",
                "course_name": "Algorithms - I",
                "day_of_week": "Monday",
                "start_time": "03:00 PM",
                "end_time": "03:55 PM",
                "location": "NC323",
            },
            {
                "course_code": "MA20205",
                "course_name": "Probability",
                "day_of_week": "Monday",
                "start_time": "08:00 AM",
                "end_time": "08:55 AM",
                "location": "NR222",
            },
        ],
    )
    out = await get_user_schedule("25CH10025", target_day="Monday")
    assert out.index("08:00") < out.index("15:00")


@pytest.mark.asyncio
async def test_search_all_filters_sentinel_entities():
    no_res = [
        CampusEntity(
            id="err",
            entity_type="notice",
            title="No Results",
            description="No matches",
            source_url="none",
        )
    ]
    tool_err = [
        CampusEntity(
            id="err",
            entity_type="notice",
            title="Tool Error",
            description="Network timeout",
            source_url="none",
        )
    ]
    real_course = [
        CampusEntity(
            id="course:cs10001",
            entity_type="course",
            title="PDS",
            source_url="http://test",
        )
    ]

    with (
        patch("kgp_mcp.server.search_courses", new=AsyncMock(return_value=real_course)),
        patch("kgp_mcp.server.get_erp_timetable", new=AsyncMock(return_value=no_res)),
        patch("kgp_mcp.server.find_gymkhana_events", new=AsyncMock(return_value=tool_err)),
        patch("kgp_mcp.server.search_locations", new=AsyncMock(return_value=no_res)),
        patch("kgp_mcp.server.find_societies", new=AsyncMock(return_value=no_res)),
    ):
        res = await search_all("PDS")

    assert len(res["results"]["academic"]) == 1
    assert res["results"]["erp_timetable"] == []
    assert "events" not in res["results"]
    assert res["errors"] == [{"source": "events", "error": "Network timeout"}]


def test_sqlite_cache_ttl_and_mtime_invalidation(tmp_path: Path, monkeypatch):
    cache_db = tmp_path / "cache.db"
    src_file = tmp_path / "source.json"
    src_file.write_text("[]", encoding="utf-8")

    monkeypatch.setattr(cache_mod, "DB_PATH", cache_db)
    monkeypatch.setattr(cache_mod, "DATA_DIR", tmp_path)

    cache_mod.init_db()
    cache_mod.set_cache("k1", {"v": 1}, ttl_seconds=60, source_file=str(src_file))
    assert cache_mod.get_cache("k1", source_file=str(src_file)) == {"v": 1}

    # Touch source file with newer mtime -> invalidates cache
    future_t = time.time() + 10
    os.utime(src_file, (future_t, future_t))
    assert cache_mod.get_cache("k1", source_file=str(src_file)) is None

    # Expired TTL -> returns None
    cache_mod.set_cache("k2", {"v": 2}, ttl_seconds=-1)
    assert cache_mod.get_cache("k2") is None
