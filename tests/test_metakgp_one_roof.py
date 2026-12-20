"""Comprehensive tests for MetaKGP One-Roof adapters, FTS5 index, health endpoints, and unified search_all."""
import importlib
import inspect
import json
import pkgutil
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import kgp_mcp.adapters as adapters_pkg
import kgp_mcp.infrastructure.cache as cache_mod
import kgp_mcp.infrastructure.entity_index as entity_index
import kgp_mcp.server as server
from kgp_mcp.adapters.base import SourceAdapter, parse_json_response
from kgp_mcp.adapters.calendar_adapter import CalendarAdapter, is_pdf_bytes
from kgp_mcp.adapters.chillzone_adapter import ChillZoneAdapter
from kgp_mcp.adapters.gyfe_adapter import GYFEAdapter
from kgp_mcp.adapters.iqps_adapter import IQPSAdapter, normalize_exam_type
from kgp_mcp.adapters.metakgp_wiki_adapter import MetaKGPWikiAdapter
from kgp_mcp.adapters.naarad_adapter import NaaradAdapter
from kgp_mcp.adapters.wimp_adapter import WIMPAdapter
from kgp_mcp.models.campus_entity import CampusEntity


@pytest.fixture
def isolated_stores(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(cache_mod, "DB_PATH", tmp_path / "cache.db")
    monkeypatch.setattr(cache_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(entity_index, "DB_PATH", tmp_path / "entity_fts.db")
    for adapter in (
        server._metakgp_wiki_adapter,
        server._iqps_adapter,
        server._chillzone_adapter,
        server._wimp_adapter,
        server._gyfe_adapter,
        server._naarad_adapter,
    ):
        monkeypatch.setattr(adapter, "use_live", False)
    return tmp_path


# ------------------------------------------------------------------ 1. MetaKGP Wiki
@pytest.mark.asyncio
async def test_metakgp_wiki_fixture_live_and_fallback(isolated_stores: Path):
    adapter = MetaKGPWikiAdapter(use_live=False)
    entities = await adapter.get_entities()
    assert len(entities) >= 6
    assert all(e.entity_type == "wiki" for e in entities)
    assert adapter.last_source_type == "fixture"
    assert any("V1" in e.metadata.get("room_codes", []) for e in entities)
    assert any("F142" in e.metadata.get("room_codes", []) for e in entities)

    # Live MediaWiki API path
    async def mock_wiki_api(url: str, params: dict) -> dict:
        return {
            "query": {
                "search": [
                    {"title": "Tikka", "snippet": "Popular <span>canteen</span> near V1 and Pan Loop."}
                ]
            }
        }

    live_adapter = MetaKGPWikiAdapter(http_fetcher=mock_wiki_api, use_live=True)
    live_entities = await live_adapter.get_entities()
    assert len(live_entities) == 1
    assert live_adapter.last_source_type == "live"
    assert live_entities[0].title == "Tikka"
    assert "V1" in live_entities[0].metadata["room_codes"]

    # Graceful fallback when live fails
    async def failing_api(url: str, params: dict) -> dict:
        raise RuntimeError("503 MediaWiki rate limited")

    fallback_adapter = MetaKGPWikiAdapter(http_fetcher=failing_api, use_live=True)
    fb_entities = await fallback_adapter.get_entities()
    assert len(fb_entities) >= 6
    assert fallback_adapter.last_source_type == "fixture"
    assert "503" in (fallback_adapter.last_error or "")


@pytest.mark.asyncio
async def test_search_campus_wiki_tool_and_resource(isolated_stores: Path):
    v1_hits = await server.search_campus_wiki("V1", limit=5)
    assert any("Vikramshila" in e.title for e in v1_hits)

    f142_hits = await server.search_campus_wiki("F142", limit=5)
    assert any("Main Building" in e.title for e in f142_hits)

    canteen_hits = await server.search_campus_wiki("Tikka", limit=5)
    assert any("Tikka" in e.title for e in canteen_hits)

    resource_json = json.loads(await server.wiki_summary_resource("Vikramshila"))
    assert len(resource_json) >= 1
    assert resource_json[0]["entity_type"] == "wiki"


# ------------------------------------------------------------------ 2. IQPS PYQs
@pytest.mark.asyncio
async def test_iqps_adapter_and_find_pyqs(isolated_stores: Path):
    assert normalize_exam_type("mid") == "midsem"
    assert normalize_exam_type("CT") == "class_test"

    adapter = IQPSAdapter(use_live=False)
    entities = await adapter.get_entities()
    assert len(entities) >= 5
    assert all(e.entity_type == "pyq" for e in entities)

    # Live IQPS API + fallback
    async def mock_iqps(url: str, params: dict):
        return [{"course_code": "CS21003", "course_name": "FLAT", "exam_type": "midsem", "year": 2026,
                 "paper_url": "https://qp.metakgp.org/cs21003_2026.pdf"}]

    live = IQPSAdapter(http_fetcher=mock_iqps, use_live=True)
    live_res = await live.get_entities()
    assert len(live_res) == 1 and live_res[0].metadata["year"] == 2026 and live.last_source_type == "live"

    async def fail_iqps(url: str, params: dict):
        raise RuntimeError("IQPS timeout")

    fb = IQPSAdapter(http_fetcher=fail_iqps, use_live=True)
    assert len(await fb.get_entities()) >= 5 and fb.last_source_type == "fixture"

    # Tool filtering
    mid = await server.find_pyqs("CH21202", exam_type="mid", year=2025)
    assert len(mid) == 1
    assert mid[0].metadata["exam_type"] == "midsem"
    assert mid[0].source_url.startswith("https://qp.metakgp.org/")

    ct = await server.find_pyqs("CH21202", exam_type="class_test")
    assert len(ct) == 1 and ct[0].metadata["year"] == 2024

    missing = await server.find_pyqs("ZZ99999")
    assert missing[0].title == "No Results"


# ------------------------------------------------------------------ 3. ChillZone
@pytest.mark.asyncio
async def test_chillzone_adapter_and_find_empty_rooms(isolated_stores: Path):
    # Monday 10:15 -> NC314 & V1 occupied; NC141 (free until 11:00), NR222, V2, F116 (free until 14:00), F142 free
    rooms = await server.find_empty_rooms(day="Mon", time="10:15")
    room_codes = {r.metadata["room"] for r in rooms}
    assert "NC314" not in room_codes
    assert "V1" not in room_codes
    assert {"NC141", "NR222", "V2", "F116", "F142"} <= room_codes
    nc141 = next(r for r in rooms if r.metadata["room"] == "NC141")
    assert nc141.metadata["free_until"] == "11:00" and nc141.metadata["is_empty"] is True

    # Building filter + 12-hour input ("02:15 PM" == 14:15 -> F116 is occupied, F142 is empty)
    main_rooms = await server.find_empty_rooms(day="Monday", time="02:15 PM", building="Main Building")
    assert [r.metadata["room"] for r in main_rooms] == ["F142"]

    # Invalid time degrades gracefully to Tool Error
    bad = await server.find_empty_rooms(day="Monday", time="not-a-time")
    assert bad[0].title == "Tool Error"

    # Live error fallback
    async def fail_cz(url: str):
        raise RuntimeError("ChillZone offline")

    fb = ChillZoneAdapter(http_fetcher=fail_cz, use_live=True)
    assert len(await fb.find_empty_rooms(day="Monday", time="10:15")) >= 4
    assert fb.last_source_type == "fixture"


# ------------------------------------------------------------------ 4. WIMP
@pytest.mark.asyncio
async def test_wimp_adapter_and_find_professor(isolated_stores: Path):
    profs = await server.find_professor("Sen", department="CS")
    assert len(profs) == 1
    assert profs[0].entity_type == "faculty"
    assert profs[0].metadata["office"] == "CSE-305"
    assert len(profs[0].metadata["schedule_slots"]) == 2
    assert profs[0].metadata["schedule_slots"][0]["start"] == "15:00"

    by_research = await server.find_professor("Mass Transfer", department="chemical")
    assert len(by_research) == 1 and "Sharma" in by_research[0].title

    async def fail_wimp(url: str):
        raise RuntimeError("WIMP down")

    fb = WIMPAdapter(http_fetcher=fail_wimp, use_live=True)
    assert len(await fb.get_entities()) >= 3 and fb.last_source_type == "fixture"


# ------------------------------------------------------------------ 5. GYFE
@pytest.mark.asyncio
async def test_gyfe_adapter_and_browse_electives_with_insights(isolated_stores: Path):
    slot_f3 = await server.browse_electives(slot="F3")
    codes = {e.metadata["course_code"] for e in slot_f3}
    assert {"CS60050", "AI61002"} <= codes

    ch_elec = await server.browse_electives(department="CH", query="Mass")
    assert len(ch_elec) == 1
    insights = ch_elec[0].metadata["course_insights"]
    assert insights["available"] is True
    assert insights["pooled_stats"]["total_students"] == 240
    assert insights["resource_uri"] == "kgp://courses/CH21202"
    assert "self-reported" in insights["caveat"]

    async def fail_gyfe(url: str):
        raise RuntimeError("GYFE down")

    fb = GYFEAdapter(http_fetcher=fail_gyfe, use_live=True)
    assert len(await fb.get_entities()) >= 4 and fb.last_source_type == "fixture"


# ------------------------------------------------------------------ 6. Naarad
@pytest.mark.asyncio
async def test_naarad_adapter_and_get_campus_notices(isolated_stores: Path):
    notices = await server.get_campus_notices(category="placement")
    assert len(notices) == 1
    assert notices[0].entity_type == "notice"
    assert "CDC" in notices[0].title
    assert notices[0].timing_confirmed is True

    all_notices = await server.get_campus_notices()
    assert len(all_notices) >= 4
    dates = [n.metadata["published_date"] for n in all_notices]
    assert dates == sorted(dates, reverse=True)

    async def fail_naarad(url: str):
        raise RuntimeError("Naarad down")

    fb = NaaradAdapter(http_fetcher=fail_naarad, use_live=True)
    assert len(await fb.get_entities()) >= 4 and fb.last_source_type == "fixture"


# ------------------------------------------------------------------ 7. FTS5, Health & search_all
def test_entity_fts_index_ranking_and_injection_safety(isolated_stores: Path):
    items = [
        CampusEntity(id="wiki:v1", entity_type="wiki", title="Vikramshila V1", description="Lecture hall", source_url="x"),
        CampusEntity(id="wiki:lib", entity_type="wiki", title="Central Library", description="Reading rooms", source_url="x"),
    ]
    assert entity_index.index_entities("wiki", items) == 2
    hits = entity_index.search_entities_fts("Vikram", domain="wiki")
    assert [h.id for h in hits] == ["wiki:v1"]
    assert entity_index.search_entities_fts('"; DROP TABLE indexed_entities; --') == []
    assert len(entity_index.search_entities_fts("Library")) == 1


@pytest.mark.asyncio
async def test_search_all_unified_domains_and_partial_degradation(isolated_stores: Path):
    with (
        patch("kgp_mcp.server.find_gymkhana_events", new=AsyncMock(return_value=[])),
        patch("kgp_mcp.server.search_locations", new=AsyncMock(return_value=[])),
        patch("kgp_mcp.server.get_hall_info", new=AsyncMock(return_value=[])),
        patch("kgp_mcp.server.find_pyqs", new=AsyncMock(side_effect=RuntimeError("IQPS rate limit"))),
    ):
        res = await server.search_all("Mass Transfer", limit=5)

    for domain in ("academic", "erp_timetable", "events", "locations", "hall", "societies", "wiki", "professors", "notices"):
        assert domain in res["results"]
    assert "pyqs" not in res["results"]
    assert res["errors"] == [{"source": "pyqs", "error": "IQPS rate limit"}]
    assert len(res["warnings"]) == 1 and "pyqs" in res["warnings"][0]
    assert len(res["results"]["professors"]) >= 1  # Prof. A. Sharma (Mass Transfer)


@pytest.mark.asyncio
async def test_adapter_health_tool_resource_and_http_route(isolated_stores: Path):
    # Trigger a couple of adapters so telemetry is populated
    await server.search_campus_wiki("Vikramshila")
    await server.find_empty_rooms(day="Monday", time="10:15")

    health = server.get_adapter_health()
    assert health["status"] in ("healthy", "degraded")
    assert health["adapter_count"] >= 18
    for key in (
        "metakgp_wiki", "iqps", "chillzone", "wimp", "gyfe", "naarad", "kronos",
        "gymkhana_campus", "gymkhana_awards", "gymkhana_elections", "gymkhana_gc_results", "crawl4ai",
    ):
        assert key in health["adapters"]
    assert health["adapters"]["metakgp_wiki"]["last_fetch"] is not None
    assert health["adapters"]["chillzone"]["source_type"] == "fixture"

    # MCP resource matches
    res_json = json.loads(server.adapter_health_resource())
    assert res_json["adapter_count"] == health["adapter_count"]

    # Streamable HTTP custom route /health/adapters
    app = server.mcp.streamable_http_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/health/adapters")
    assert resp.status_code == 200
    body = resp.json()
    assert body["adapter_count"] == health["adapter_count"]
    assert "metakgp_wiki" in body["adapters"]


@pytest.mark.asyncio
async def test_all_one_roof_tools_and_resources_registered():
    tools = {t.name: t for t in await server.mcp.list_tools()}
    expected_new = {
        "search_campus_wiki",
        "find_pyqs",
        "find_empty_rooms",
        "find_professor",
        "browse_electives",
        "get_campus_notices",
        "get_adapter_health",
    }
    assert expected_new <= set(tools)
    for name in expected_new:
        assert tools[name].input_schema["type"] == "object"

    templates = {str(t.uri_template) for t in await server.mcp.list_resource_templates()}
    resources = {str(r.uri) for r in await server.mcp.list_resources()}
    assert "kgp://wiki/summary/{topic}" in templates
    assert "kgp://health/adapters" in resources


# ------------------------------------------------------------------ 8. Uniform SourceAdapter Contract
def test_all_source_adapters_follow_uniform_fetch_contract():
    """Every SourceAdapter subclass must accept fetch(query='') and get_entities(query='') without TypeError."""
    discovered: list[type[SourceAdapter]] = []
    for modinfo in pkgutil.iter_modules(adapters_pkg.__path__):
        if modinfo.name in ("base", "event_utils"):
            continue
        mod = importlib.import_module(f"kgp_mcp.adapters.{modinfo.name}")
        for _, obj in inspect.getmembers(mod):
            try:
                is_adapter = (
                    issubclass(obj, SourceAdapter)
                    and obj is not SourceAdapter
                    and obj.__module__ == mod.__name__
                )
            except TypeError:
                is_adapter = False
            if is_adapter:
                discovered.append(obj)

    assert len(discovered) >= 17
    for cls in discovered:
        for method_name in ("fetch", "get_entities"):
            sig = inspect.signature(getattr(cls, method_name))
            # Must accept no-arg call, positional query arg, and keyword query arg
            sig.bind(object())
            sig.bind(object(), "test_query")
            sig.bind(object(), query="test_query")


@pytest.mark.asyncio
async def test_metakgp_adapters_fetch_parse_roundtrip_with_query(isolated_stores: Path):
    """All 6 MetaKGP adapters accept positional and keyword query in fetch(), parse(), and to_campus_entity()."""
    cases = [
        (MetaKGPWikiAdapter(use_live=False), "V1"),
        (IQPSAdapter(use_live=False), "CH21202"),
        (ChillZoneAdapter(use_live=False), "Nalanda"),
        (WIMPAdapter(use_live=False), "Sen"),
        (GYFEAdapter(use_live=False), "CS"),
        (NaaradAdapter(use_live=False), "CDC"),
    ]
    for adapter, query in cases:
        raw_all = await adapter.fetch()
        raw_pos = await adapter.fetch(query)
        raw_kw = await adapter.fetch(query=query)
        assert len(raw_all) >= len(raw_pos) >= 1
        assert raw_pos == raw_kw
        assert adapter.last_source_type == "fixture"

        entities = await adapter.parse(raw_pos)
        assert len(entities) >= 1
        assert all(isinstance(e, CampusEntity) for e in entities)
        single = adapter.to_campus_entity(raw_pos[0])
        assert isinstance(single, CampusEntity)


def test_parse_json_response_rejects_html_login_pages():
    html_resp = httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, text="<!DOCTYPE html><html>Login</html>")
    with pytest.raises(ValueError, match="HTML instead of JSON"):
        parse_json_response(html_resp, "Naarad")

    ok_resp = httpx.Response(200, headers={"content-type": "application/json"}, json={"notices": []})
    assert parse_json_response(ok_resp, "Naarad") == {"notices": []}


@pytest.mark.asyncio
async def test_calendar_adapter_rejects_html_and_uses_json_fixture(tmp_path: Path):
    assert is_pdf_bytes(b"%PDF-1.7\n...") is True
    assert is_pdf_bytes(b"<!DOCTYPE html><html>Not Found</html>") is False

    adapter = CalendarAdapter(
        url="https://invalid.example.test/cal.pdf",
        local_pdf_path=tmp_path / "missing.pdf",
    )
    with pytest.raises(ValueError, match="missing %PDF- header"):
        await adapter.parse(b"<html>404 Not Found</html>")

    # When remote returns HTML/fails and local PDF is missing/scanned, falls back cleanly to JSON fixture
    with patch.object(adapter, "fetch", new=AsyncMock(side_effect=ValueError("missing %PDF- header"))):
        entities = await adapter.get_entities()

    assert len(entities) >= 10
    assert adapter.last_source_type == "fixture"
    assert all(e.entity_type == "calendar_entry" for e in entities)
    assert any("MID-AUTUMN" in e.title.upper() for e in entities)
