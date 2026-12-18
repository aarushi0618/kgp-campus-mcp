"""Tests for Crawl4AI adapter (HTTP fallback path), Gymkhana crawl adapter and Kronos adapter."""
from pathlib import Path

import pytest
from pydantic import ValidationError

from kgp_mcp.adapters.crawl4ai_adapter import Crawl4AIAdapter, crawl4ai_available, is_crawl_allowed
from kgp_mcp.adapters.event_utils import classify_event_subtype, normalize_date, normalize_time
from kgp_mcp.adapters.gymkhana_adapter import GymkhanaCampusAdapter
from kgp_mcp.adapters.gymkhana_api_adapter import GymkhanaAPIAdapter
from kgp_mcp.adapters.kronos_adapter import KronosAdapter, normalize_record
from kgp_mcp.models.campus_entity import CampusEntity
from kgp_mcp.models.extraction import CourseEntity, EventEntity, NoticeEntity

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
BASE = "https://gymkhana.iitkgp.ac.in"


def make_fetcher(pages: dict[str, str]):
    calls: list[str] = []

    async def fetch(url: str) -> str:
        calls.append(url)
        if url not in pages:
            raise RuntimeError(f"404 {url}")
        return pages[url]

    fetch.calls = calls  # type: ignore[attr-defined]
    return fetch


EVENTS_HTML = (SAMPLES / "gymkhana_events.html").read_text(encoding="utf-8")
HOME_HTML = (SAMPLES / "gymkhana_home.html").read_text(encoding="utf-8")


def test_url_guard_blocks_private_and_authenticated_pages():
    assert is_crawl_allowed("https://gymkhana.iitkgp.ac.in/events")
    assert is_crawl_allowed("https://erp.iitkgp.ac.in/Acad/public/curriculum.htm")
    assert not is_crawl_allowed("https://erp.iitkgp.ac.in/Acad/student/view_stud_time_table.jsp")
    assert not is_crawl_allowed("https://example.com/events")
    assert not is_crawl_allowed("file:///etc/passwd")
    assert not is_crawl_allowed("not a url")


@pytest.mark.asyncio
async def test_fetch_refuses_authenticated_erp_url():
    adapter = Crawl4AIAdapter("https://erp.iitkgp.ac.in/Acad/student/view_stud_time_table.jsp")
    with pytest.raises(ValueError, match="not allowed"):
        await adapter.fetch()


def test_crawl4ai_is_optional_and_fallback_is_selected():
    adapter = Crawl4AIAdapter(f"{BASE}/events", use_crawl4ai=True)
    assert adapter.use_crawl4ai is crawl4ai_available()  # never True when the package is missing
    assert Crawl4AIAdapter(f"{BASE}/events", use_crawl4ai=False).use_crawl4ai is False


@pytest.mark.asyncio
async def test_heuristic_event_extraction_with_timing_flags_and_subtypes():
    adapter = Crawl4AIAdapter(
        f"{BASE}/events", model=EventEntity, use_crawl4ai=False, delay_seconds=0,
        http_fetcher=make_fetcher({f"{BASE}/events": EVENTS_HTML}),
    )
    entities = {e.title: e for e in await adapter.get_entities()}
    assert len(entities) == 4

    hack = entities["KOSS Open Source Hackathon"]
    assert hack.entity_type == "event"
    assert hack.metadata["event_date"] == "2026-11-12" and hack.metadata["event_time"] == "10:00"
    assert hack.metadata["venue"] == "Vikramshila Complex"
    assert hack.metadata["subtype"] == "technical" and hack.timing_confirmed is True
    assert hack.metadata["extractor"] == "heuristic" and hack.confidence == pytest.approx(0.6)

    drama = entities["Spring Fest Dramatics Night"]
    assert drama.timing_confirmed is False  # "Date to be announced"
    assert drama.metadata["subtype"] == "cultural"
    assert "Tagore" in drama.metadata["venue"]

    cricket = entities["Inter-Hall Cricket Final"]
    assert cricket.metadata["event_date"] == "2026-11-20" and cricket.metadata["event_time"] == "16:30"
    assert cricket.metadata["subtype"] == "sports" and cricket.timing_confirmed is True

    election = entities["Election nominations open for Senate"]
    assert election.metadata["subtype"] == "election"
    assert election.metadata["event_date"] == "2026-12-05"
    assert election.timing_confirmed is False  # date but no time


@pytest.mark.asyncio
async def test_notice_and_course_models():
    notice_adapter = Crawl4AIAdapter(
        f"{BASE}/notices", model=NoticeEntity, use_crawl4ai=False, delay_seconds=0,
        http_fetcher=make_fetcher({f"{BASE}/notices": "<article><h2>GC results declared</h2><p>Published 3 Nov 2026. Cricket and football.</p></article>"}),
    )
    [notice] = await notice_adapter.get_entities()
    assert notice.entity_type == "notice" and notice.metadata["published_date"] == "2026-11-03"
    assert notice.metadata["subtype"] == "sports"

    course_adapter = Crawl4AIAdapter(
        "https://erp.iitkgp.ac.in/Acad/public/curriculum.html", model=CourseEntity, use_crawl4ai=False, delay_seconds=0,
        http_fetcher=make_fetcher({
            "https://erp.iitkgp.ac.in/Acad/public/curriculum.html":
            "<ul><li>CS21003 Formal Languages and Automata Theory</li><li>No code in this row</li></ul>"}),
    )
    [course] = await course_adapter.get_entities()
    assert course.id == "course:cs21003" and course.entity_type == "course"
    assert course.metadata["course_code"] == "CS21003"
    assert "Formal Languages" in course.title


@pytest.mark.asyncio
async def test_markdown_pages_are_parsed():
    adapter = Crawl4AIAdapter(f"{BASE}/events", use_crawl4ai=False, delay_seconds=0)
    entities = await adapter.parse([{"url": f"{BASE}/events", "markdown": "# Events\n- Workshop on AI 5 Dec 2026 6 PM at Main Hall\n"}])
    workshop = next(e for e in entities if "Workshop" in e.title)
    assert workshop.metadata["event_date"] == "2026-12-05" and workshop.metadata["event_time"] == "18:00"


@pytest.mark.asyncio
async def test_discovery_mode_ranks_relevant_same_site_links():
    fetcher = make_fetcher({
        BASE: HOME_HTML, f"{BASE}/events": EVENTS_HTML,
        f"{BASE}/elections": EVENTS_HTML,
    })
    adapter = Crawl4AIAdapter(
        BASE, query="upcoming events, elections", mode="discovery", max_pages=3,
        http_fetcher=fetcher, use_crawl4ai=False, delay_seconds=0,
    )
    assert adapter.rank_links(HOME_HTML, BASE, adapter.query) == [f"{BASE}/events", f"{BASE}/elections"]
    pages = await adapter.fetch()
    assert [p["url"] for p in pages] == [BASE, f"{BASE}/events", f"{BASE}/elections"]
    assert not any("evil.example.com" in c for c in fetcher.calls)  # type: ignore[attr-defined]
    assert len(await adapter.parse(pages)) == 4  # duplicates across pages are de-duplicated


@pytest.mark.asyncio
async def test_gymkhana_campus_adapter_sections_and_partial_failure():
    elections_html = "<article><h2>Senate Election 2026</h2><p>Polling on 2026-12-10 at 9:00 AM at Main Building</p></article>"
    fetcher = make_fetcher({f"{BASE}/events": EVENTS_HTML, f"{BASE}/elections": elections_html})
    adapter = GymkhanaCampusAdapter(BASE, sections=["events", "elections", "notices"], http_fetcher=fetcher,
                                    use_crawl4ai=False, delay_seconds=0)
    entities = {e.title: e for e in await adapter.get_entities()}  # /notices 404s -> skipped, not fatal

    senate = entities["Senate Election 2026"]
    assert senate.metadata["subtype"] == "election" and senate.metadata["section"] == "elections"
    assert senate.timing_confirmed is True
    assert entities["Spring Fest Dramatics Night"].timing_confirmed is False
    assert entities["Inter-Hall Cricket Final"].metadata["subtype"] == "sports"

    broken = GymkhanaCampusAdapter(BASE, sections=["events"], http_fetcher=make_fetcher({}), use_crawl4ai=False, delay_seconds=0)
    with pytest.raises(RuntimeError, match="All Gymkhana sections failed"):
        await broken.get_entities()


def test_api_adapter_subtype_and_timing_flags():
    adapter = GymkhanaAPIAdapter(is_event=True)
    timed = adapter.to_campus_entity({"id": "a1", "title": "AI Hackathon", "is_event": True, "event_date": "2026-10-10T14:00:00Z"})
    assert timed and timed.timing_confirmed is True and timed.metadata["subtype"] == "technical"
    assert timed.source_priority == 80
    no_date = adapter.to_campus_entity({"id": "a2", "title": "Cultural Night", "is_event": True, "event_date": None})
    assert no_date and no_date.timing_confirmed is False and no_date.metadata["subtype"] == "cultural"
    midnight = adapter.to_campus_entity({"id": "a3", "title": "Voting day", "is_event": True, "event_date": "2026-10-10T00:00:00Z"})
    assert midnight and midnight.timing_confirmed is False and midnight.metadata["subtype"] == "election"


def test_event_utils():
    assert classify_event_subtype("Senate election nominations") == "election"
    assert classify_event_subtype("Inter-IIT football") == "sports"
    assert classify_event_subtype("Annual dance fest") == "cultural"
    assert classify_event_subtype("General update") == "notice"
    assert normalize_date("on 05.12.2026") == "2026-12-05"
    assert normalize_date("Dec 5, 2026") == "2026-12-05"
    assert normalize_date("31.02.2026") is None
    assert normalize_date("no date") is None
    assert normalize_time("at 5 pm") == "17:00" and normalize_time("12:30 AM") == "00:30"
    assert normalize_time("starts 17:45") == "17:45" and normalize_time("nothing") is None


def test_pydantic_schema_validation():
    with pytest.raises(ValidationError):
        EventEntity()  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        CourseEntity(title="x")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        CampusEntity(id="x", entity_type="bogus", title="t", source_url="u")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        CampusEntity(id="x", entity_type="event", title="t", source_url="u", confidence=1.5)
    ok = CampusEntity(id="g", entity_type="grade_distribution", title="t", source_url="u")
    assert (ok.source_priority, ok.confidence, ok.timing_confirmed, ok.is_stale) == (50, 1.0, True, False)
    assert "title" in EventEntity.model_json_schema()["required"]


@pytest.mark.asyncio
async def test_kronos_adapter_json_and_csv_fixtures(tmp_path: Path):
    entities = await KronosAdapter(SAMPLES / "kronos_grades.json").get_entities()
    assert len(entities) == 3 and all(e.entity_type == "grade_distribution" for e in entities)
    ch = next(e for e in entities if "Autumn 2024" in e.title and e.metadata["course_code"] == "CH21202")
    assert ch.metadata["grades"] == {"EX": 12, "A": 30, "B": 41, "C": 22, "D": 9, "P": 4, "F": 2}
    assert ch.metadata["total_students"] == 120 and ch.metadata["data_source"] and ch.metadata["last_updated"]

    [csv_entity] = await KronosAdapter(SAMPLES / "kronos_grades.csv").get_entities()
    assert csv_entity.metadata["course_code"] == "MA20205" and csv_entity.metadata["grades"]["EX"] == 15

    assert await KronosAdapter(tmp_path / "missing.json").get_entities() == []
    assert normalize_record({"title": "no code"}) is None
    assert normalize_record({"code": "cs1", "EX": "x", "A": "3"})["grades"]["A"] == 3  # type: ignore[index]
