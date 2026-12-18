"""KGP Campus Intelligence MCP Server (MCP SDK v2)."""
import argparse
import asyncio
import json
import logging
import re
import traceback
from pathlib import Path
from typing import Any, Literal

from mcp.server import MCPServer

from kgp_mcp.adapters.academic_adapter import AcademicAdapter
from kgp_mcp.adapters.calendar_adapter import CalendarAdapter
from kgp_mcp.adapters.erp_adapter import ERPAdapter
from kgp_mcp.adapters.faculty_adapter import FacultyAdapter
from kgp_mcp.adapters.gymkhana_adapter import GymkhanaCampusAdapter, GymkhanaHTMLAdapter
from kgp_mcp.adapters.gymkhana_api_adapter import GymkhanaAPIAdapter
from kgp_mcp.adapters.location_adapter import LocationAdapter
from kgp_mcp.config import GYMKHANA_LLM_SECTIONS
from kgp_mcp.domain.scheduling import find_free_gaps
from kgp_mcp.infrastructure import course_store
from kgp_mcp.infrastructure.cache import get_cache, set_cache
from kgp_mcp.infrastructure.cache import init_db as init_cache_db
from kgp_mcp.infrastructure.database import get_classes
from kgp_mcp.infrastructure.osm_client import OSMClient
from kgp_mcp.models.campus_entity import CampusEntity
from kgp_mcp.services.insights_service import get_course_insights as _get_course_insights
from kgp_mcp.services.planner_service import (
    SYSTEM_DIRECTIVE_TEXT,
)
from kgp_mcp.services.planner_service import (
    get_fused_daily_timeline as _get_fused_daily_timeline,
)
from kgp_mcp.services.planner_service import (
    smart_activity_planner as _smart_activity_planner,
)
from kgp_mcp.services.schedule_service import (
    build_schedule,
    parse_date,
    resolve_user_id,
)
from kgp_mcp.services.schedule_service import export_schedule_ics as _export_schedule_ics

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Absolute paths regardless of CWD
ROOT_DIR = Path(__file__).resolve().parent.parent.parent
DATA_DIR = ROOT_DIR / "data"
DATA_FILE = DATA_DIR / "societies_dump.json"
ERP_DATA_FILE = DATA_DIR / "erp_timetable_data.json"
COURSES_DATA_FILE = DATA_DIR / "courses_dump.json"
FACULTY_DATA_FILE = DATA_DIR / "faculty_parsed_cache.json"
COORDINATES_DATA_FILE = DATA_DIR / "hall_coordinates.json"
ERROR_LOG_FILE = DATA_DIR / "mcp_error_log.txt"

mcp = MCPServer("KGP Campus Intelligence")
init_cache_db()

# ---------------- Adapters ----------------
_academic_adapter = AcademicAdapter()
_erp_adapter = ERPAdapter()
_calendar_adapter = CalendarAdapter(url="https://www.iitkgp.ac.in/documents/ACADEMIC_CALENDAR_2026_27.pdf")
_location_adapter = LocationAdapter(url="https://hmc.iitkgp.ac.in/web/warden/", osm_client=OSMClient())
_faculty_adapter = FacultyAdapter()
_gymkhana_events_api = GymkhanaAPIAdapter(is_event=True, limit=100)

_gymkhana_llm_adapters = {
    name: GymkhanaHTMLAdapter(
        url=cfg["url"], entity_type=cfg["entity_type"], schema_description=cfg["schema_description"],
        example_json=cfg["example_json"], ttl=cfg["ttl"], tag=name,
    ) for name, cfg in GYMKHANA_LLM_SECTIONS.items()
}

DEPT_MAP = {
    "chemical": "CH", "chem": "CH", "ch": "CH",
    "computer science": "CS", "cse": "CS", "cs": "CS",
    "mechanical": "ME", "mech": "ME", "me": "ME",
    "electrical": "EE", "ee": "EE",
    "electronics": "EC", "ece": "EC", "ec": "EC",
    "civil": "CE", "ce": "CE",
    "aerospace": "AE", "ae": "AE",
    "biotech": "BT", "biotechnology": "BT", "bt": "BT",
    "mathematics": "MA", "maths": "MA", "ma": "MA",
    "physics": "PH", "ph": "PH",
    "chemistry": "CY", "cy": "CY",
    "metallurgy": "MT", "mt": "MT",
    "mining": "MI", "mi": "MI",
    "ocean": "NA", "naval": "NA", "na": "NA",
    "agricultural": "AG", "agfe": "AG", "ag": "AG",
    "architecture": "AR", "ar": "AR",
    "geology": "GG", "geophysics": "GG", "gg": "GG",
    "humanities": "HS", "hss": "HS", "hs": "HS",
    "industrial": "IM", "ise": "IM", "im": "IM",
    "artificial intelligence": "AI", "ai": "AI",
}


def _log_and_make_error_entity(tool_name: str, exc: Exception) -> list[CampusEntity]:
    try:
        ERROR_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(ERROR_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"\n--- Error in {tool_name} ---\n{traceback.format_exc()}\n")
    except Exception as log_err:
        logger.error(f"Failed to write to {ERROR_LOG_FILE}: {log_err}")
    return [
        CampusEntity(
            id="err",
            entity_type="notice",
            title="Tool Error",
            description=str(exc)[:1000],
            source_url="none",
            metadata={"tool": tool_name},
        )
    ]


def _make_no_results_entity(tool_name: str, message: str = "The tool ran but found 0 matches.") -> list[CampusEntity]:
    return [
        CampusEntity(
            id="err",
            entity_type="notice",
            title="No Results",
            description=message,
            source_url="none",
            metadata={"tool": tool_name},
        )
    ]


async def _get_cached_entities(cache_key: str, adapter, ttl: int = 86400, source_file: str | None = None) -> list[CampusEntity]:
    """Helper to load CampusEntity list from SQLite cache (auto-invalidated if source_file is modified)."""
    try:
        cached = get_cache(cache_key, source_file=source_file)
        if cached is not None:
            try:
                return [CampusEntity(**item) for item in cached]
            except Exception as e:
                logger.warning(f"Cached data deserialization failed for {cache_key}, refetching: {e}")

        entities = await adapter.get_entities()
        if entities:
            set_cache(
                cache_key,
                [e.model_dump(mode="json") for e in entities],
                ttl_seconds=ttl,
                source_file=source_file,
            )
        return entities
    except Exception as e:
        logger.error(f"_get_cached_entities failed for {cache_key}: {e}")
        return []


# ---------------- Core Tools ----------------
@mcp.tool()
async def search_courses(query: str | None = None) -> list[CampusEntity]:
    """Search academic courses by keyword across all departments."""
    try:
        entities = await _get_cached_entities(
            "courses_all", _academic_adapter, ttl=86400, source_file=str(COURSES_DATA_FILE)
        )
        q = (query or "").lower().strip()
        if not q:
            results = entities
        else:
            results = [
                e for e in entities
                if q in (e.title or "").lower()
                or q in (e.description or "").lower()
                or q in str(e.metadata.get("course_code", "")).lower()
            ]
            # Rank by SQLite FTS5 relevance when the ERP course store has been built
            rank = {r["course_code"]: i for i, r in enumerate(course_store.search_courses_fts(q))}
            if rank:
                results.sort(key=lambda e: rank.get(str(e.metadata.get("course_code", "")).upper(), len(rank)))
        return results
    except Exception as e:
        return _log_and_make_error_entity("search_courses", e)


_IGNORED_FACULTY_TITLES = {
    "announcements",
    "about the department",
    "faculty",
    "faculty members",
    "people",
    "view profile",
    "email",
}


def _is_valid_faculty_entity(entity: CampusEntity) -> bool:
    title_clean = (entity.title or "").strip().lower()
    if not title_clean or title_clean in _IGNORED_FACULTY_TITLES:
        return False
    return not title_clean.startswith("about the ")


@mcp.tool()
async def search_faculty(query: str | None = None, department: str | None = None) -> list[CampusEntity]:
    """Search for faculty members by name, research area, or department."""
    try:
        entities = await _get_cached_entities(
            "faculty_all", _faculty_adapter, ttl=86400, source_file=str(FACULTY_DATA_FILE)
        )
        results = [e for e in entities if _is_valid_faculty_entity(e)]

        if department:
            d = department.lower().strip()
            target_code = DEPT_MAP.get(d, d.upper())
            strict_code_match = (d in DEPT_MAP) or (len(d) == 2 and d.isalpha())
            if strict_code_match:
                results = [
                    e for e in results
                    if target_code == str(e.metadata.get("department_code", "")).upper()
                ]
            else:
                dept_pattern = re.compile(rf"\b{re.escape(d)}\b", re.IGNORECASE)
                results = [
                    e for e in results
                    if target_code == str(e.metadata.get("department_code", "")).upper()
                    or bool(dept_pattern.search(str(e.metadata.get("department_name", ""))))
                ]

        if query:
            q = query.lower().strip()
            results = [
                e for e in results
                if q in (e.title or "").lower()
                or q in (e.description or "").lower()
                or q in str(e.metadata.get("research_area", "")).lower()
            ]

        if not results:
            return _make_no_results_entity("search_faculty", f"No faculty matched query='{query}', dept='{department}'")
        return results
    except Exception as e:
        return _log_and_make_error_entity("search_faculty", e)


@mcp.tool()
async def get_erp_timetable(department: str | None = None, subject_code: str | None = None) -> list[CampusEntity]:
    """Find the room number, professors, and schedule for a specific subject code (e.g., 'CH21202') or department (e.g., 'CH')."""
    try:
        if not ERP_DATA_FILE.exists():
            logger.warning(f"ERP data file not found: {ERP_DATA_FILE}")
            return _make_no_results_entity("get_erp_timetable", "ERP data file not found.")

        entities = await _get_cached_entities(
            "erp_timetable_all", _erp_adapter, ttl=86400, source_file=str(ERP_DATA_FILE)
        )
        results = entities

        if department:
            d = str(department).lower().strip()
            if d:
                target_code = DEPT_MAP.get(d, d.upper())
                results = [
                    e for e in results
                    if target_code == str(e.metadata.get("department", "")).upper()
                ]

        if subject_code:
            s = str(subject_code).strip().lower()
            if s:
                exact = [
                    e for e in results
                    if str(e.metadata.get("subject_code", "")).lower() == s
                ]
                if exact:
                    results = exact
                else:
                    results = [
                        e for e in results
                        if s in str(e.metadata.get("subject_code", "")).lower()
                        or s in str(e.metadata.get("subject_name", "")).lower()
                        or s in (e.title or "").lower()
                        or s in (e.description or "").lower()
                    ]

        if not results:
            return _make_no_results_entity("get_erp_timetable", f"No timetable found for subject='{subject_code}', dept='{department}'")
        return results
    except Exception as e:
        return _log_and_make_error_entity("get_erp_timetable", e)


@mcp.tool()
async def search_locations(query: str | None = None, facility_type: str | None = None) -> list[CampusEntity]:
    """Search campus buildings and facilities (halls, departments, etc.)."""
    try:
        entities = await _get_cached_entities(
            "locations_all", _location_adapter, ttl=604800, source_file=str(COORDINATES_DATA_FILE)
        )
        q = (query or "").lower().strip()
        results = [
            e for e in entities
            if (not q or q in (e.title or "").lower() or q in (e.description or "").lower())
            and (facility_type is None or facility_type.lower() in str(e.metadata.get("facility_type", "")).lower())
        ]
        if not results:
            return _make_no_results_entity("search_locations", f"No locations matched query='{query}', facility_type='{facility_type}'")
        return results
    except Exception as e:
        return _log_and_make_error_entity("search_locations", e)


@mcp.tool()
async def get_academic_calendar(academic_year: str | None = "2026-27", category: str | None = "calendar") -> list[CampusEntity]:
    """Retrieve the academic calendar or important dates/notices."""
    try:
        results = await _get_cached_entities(f"calendar_{academic_year or '2026-27'}", _calendar_adapter, ttl=86400)
        cat = (category or "").strip().lower()
        if cat and cat not in ("calendar", "all"):
            results = [
                e for e in results
                if cat in (e.title or "").lower() or cat in (e.description or "").lower()
            ]
        if not results:
            return _make_no_results_entity(
                "get_academic_calendar",
                f"No calendar entries found for year='{academic_year}', category='{category}'",
            )
        return results
    except Exception as e:
        return _log_and_make_error_entity("get_academic_calendar", e)


# ---------------- Gymkhana Tools ----------------
@mcp.tool()
async def find_gymkhana_events(query: str | None = None, category: str | None = None) -> list[CampusEntity]:
    """Find upcoming events from the TSG Gymkhana portal."""
    try:
        entities = await _get_cached_entities("gymkhana_events", _gymkhana_events_api, ttl=3600)

        if query:
            q = str(query).lower().strip()
            if q:
                entities = [
                    e for e in entities
                    if q in (e.title or "").lower()
                    or q in (e.description or "").lower()
                    or q in str(e.metadata.get("society", "")).lower()
                    or q in str(e.metadata.get("category", "")).lower()
                ]

        if category:
            c = str(category).lower().strip()
            if c:
                entities = [
                    e for e in entities
                    if c in str(e.metadata.get("category", "")).lower()
                    or c in str(e.metadata.get("event_category", "")).lower()
                ]

        # Sort safely by event_date string comparison (newest first) without strict datetime parsing
        entities = sorted(entities, key=lambda x: str(x.metadata.get("event_date", "")), reverse=True)
        if not entities:
            return _make_no_results_entity("find_gymkhana_events", f"No events found for query='{query}', category='{category}'")
        return entities
    except Exception as e:
        return _log_and_make_error_entity("find_gymkhana_events", e)


@mcp.tool()
async def find_societies(query: str | None = None, category: str | None = None) -> list[CampusEntity]:
    """Find student societies/clubs at IIT KGP by name or category."""
    try:
        if not DATA_FILE.exists():
            logger.warning(f"Societies dump not found at {DATA_FILE}")
            return _make_no_results_entity("find_societies", f"Societies dump file missing at {DATA_FILE}")

        with open(DATA_FILE, encoding="utf-8") as f:
            socs = json.load(f)

        results = []
        for s in socs:
            if not isinstance(s, dict):
                continue
            name = str(s.get("name", "Unknown") or "Unknown").strip()
            if not name:
                name = "Unknown"
            cat = str(s.get("category", "General") or "General").strip()
            desc = str(s.get("description", "") or "").strip()
            slug = str(s.get("slug", "") or name.lower().replace(" ", "_")).strip()

            if category:
                c = str(category).lower().strip()
                if c and c not in cat.lower():
                    continue

            if query:
                q = str(query).lower().strip()
                if q and (
                    q not in name.lower()
                    and q not in desc.lower()
                    and q not in cat.lower()
                    and q not in slug.lower()
                ):
                    continue

            results.append(CampusEntity(
                id=f"society:{slug}",
                entity_type="location",
                title=name[:200],
                description=desc[:2000],
                source_url="https://gymkhana.iitkgp.ac.in/societies",
                metadata={
                    "category": s.get("category", "General") or "General",
                    "slug": s.get("slug", "") or slug,
                },
            ))

        if not results:
            return _make_no_results_entity("find_societies", f"No societies found matching query='{query}', category='{category}'")
        return results
    except Exception as e:
        return _log_and_make_error_entity("find_societies", e)


@mcp.tool()
async def get_hall_of_fame() -> list[CampusEntity]:
    """Get IIT KGP Hall of Fame awards."""
    try:
        results = await _get_cached_entities("gymkhana_awards", _gymkhana_llm_adapters["awards"], ttl=86400)
        if not results:
            return _make_no_results_entity("get_hall_of_fame", "No Hall of Fame entries found.")
        return results
    except Exception as e:
        return _log_and_make_error_entity("get_hall_of_fame", e)


@mcp.tool()
async def get_election_info() -> list[CampusEntity]:
    """Get TSG election info and notices."""
    try:
        results = await _get_cached_entities("gymkhana_elections", _gymkhana_llm_adapters["elections"], ttl=3600)
        if not results:
            return _make_no_results_entity("get_election_info", "No election notices found.")
        return results
    except Exception as e:
        return _log_and_make_error_entity("get_election_info", e)


@mcp.tool()
async def get_gc_results() -> list[CampusEntity]:
    """Get General Championship (GC) results."""
    try:
        results = await _get_cached_entities("gymkhana_gc_results", _gymkhana_llm_adapters["gc_results"], ttl=86400)
        if not results:
            return _make_no_results_entity("get_gc_results", "No GC results found.")
        return results
    except Exception as e:
        return _log_and_make_error_entity("get_gc_results", e)


@mcp.tool()
async def get_technology_committee() -> list[CampusEntity]:
    """Get societies under the Technology Committee."""
    try:
        results = await find_societies(category="Technology")
        if not results:
            return _make_no_results_entity("get_technology_committee", "No societies found under Technology Committee.")
        return results
    except Exception as e:
        return _log_and_make_error_entity("get_technology_committee", e)


# ---------------- Personalized Class Schedule Tools ----------------
@mcp.tool()
async def get_user_schedule(user_id: str, target_day: str | None = None) -> str:
    """Fetch the student's personalized class schedule from the local SQLite shadow sync database."""
    try:
        user_clean = str(user_id or "").strip().upper()
        if not user_clean:
            return "No user_id provided. Please specify your Roll Number (e.g., '25CH10025')."

        classes = await get_classes(user_clean, target_day=target_day)
        if not classes:
            return (
                f"No schedule found for student {user_clean}. "
                "Please run python erp_shadow_sync.py in your terminal to sync your ERP timetable."
            )

        # Format output as clean Markdown grouped by day
        lines = [f"### 📅 Class Schedule for {user_clean}"]
        if target_day:
            lines[0] += f" ({target_day.strip().capitalize()})"
        lines.append("")

        current_day = None
        for c in classes:
            day = c.get("day_of_week", "Unknown Day")
            if day != current_day:
                current_day = day
                lines.append(f"#### **{current_day}**")

            code = c.get("course_code", "Unknown Code")
            name = c.get("course_name") or code
            start = c.get("start_time", "")
            end = c.get("end_time", "")
            time_str = f"{start} - {end}" if end else start
            room = c.get("location", "Not specified")

            lines.append(f"- **{time_str}** | `{code}` {name} | 📍 Room: **{room}**")

        return "\n".join(lines)
    except Exception:
        error_msg = traceback.format_exc()
        logger.error(f"get_user_schedule crashed: {error_msg}")
        try:
            ERROR_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(ERROR_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(f"\n--- Error in get_user_schedule ---\n{error_msg}\n")
        except Exception:
            pass
        return "No schedule found. Please run python erp_shadow_sync.py in your terminal to sync your ERP timetable."


@mcp.tool()
async def smart_activity_planner(
    user_id: str,
    current_location: str | None = None,
    focus_level: str | None = None,
    target_date: str | None = None,
    current_time: str | None = None,
) -> str:
    """Dynamic activity and study planner that reasons over timetable, deadlines, events, location, and focus."""
    try:
        return await _smart_activity_planner(
            user_id=user_id,
            current_location=current_location,
            focus_level=focus_level,
            target_date=target_date,
            current_time=current_time,
        )
    except Exception as e:
        error_msg = traceback.format_exc()
        logger.error(f"smart_activity_planner crashed: {error_msg}")
        return f"Could not generate planner recommendation: {e}"


@mcp.tool()
async def get_fused_daily_timeline(user_id: str, target_date: str) -> str:
    """Fuse local SQLite classes on target_date, cloud Supabase WhatsApp events on target_date,
    and cloud Supabase academic deadlines within the next 7 days into a unified daily timeline.
    """
    try:
        return await _get_fused_daily_timeline(user_id=user_id, target_date=target_date)
    except Exception as e:
        error_msg = traceback.format_exc()
        logger.error(f"get_fused_daily_timeline crashed: {error_msg}")
        try:
            ERROR_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(ERROR_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(f"\n--- Error in get_fused_daily_timeline ---\n{error_msg}\n")
        except Exception:
            pass
        return (
            f"Cloud data unavailable, showing local classes only.\n\n"
            f"Error loading timeline: {e}\n\n"
            f"{SYSTEM_DIRECTIVE_TEXT}"
        )


# ---------------- Unified Search ----------------
@mcp.tool()
async def search_all(query: str, limit: int = 20) -> dict[str, Any]:
    """Unified cross-source search across academics, ERP timetable, events, locations, and societies."""
    results_map: dict[str, list[dict[str, Any]]] = {}
    errors: list[dict[str, str]] = []
    try:
        tasks = {
            "academic": search_courses(query),
            "erp_timetable": get_erp_timetable(subject_code=query),
            "events": find_gymkhana_events(query),
            "locations": search_locations(query),
            "societies": find_societies(query=query),
        }
        gathered = await asyncio.gather(*tasks.values(), return_exceptions=True)

        for source_name, result in zip(tasks.keys(), gathered):
            if isinstance(result, BaseException):
                errors.append({"source": source_name, "error": str(result)})
                continue

            tool_errors = [e for e in result if e.id == "err" and e.title == "Tool Error"]
            if tool_errors:
                errors.append({"source": source_name, "error": tool_errors[0].description or "Tool Error"})
                continue

            real_entities = [e for e in result if e.id != "err"]
            results_map[source_name] = [e.model_dump(mode="json") for e in real_entities[:limit]]

        return {
            "query": query,
            "results": results_map,
            "errors": errors,
            "warnings": [
                f"Source '{e['source']}' unavailable ({e['error'][:120]}); returning partial results from other sources."
                for e in errors
            ],
        }
    except Exception as e:
        logger.error(f"search_all failed: {e}")
        return {
            "query": query,
            "results": {},
            "errors": [{"source": "search_all", "error": str(e)}],
            "warnings": ["search_all failed entirely; no results available."],
        }


@mcp.tool()
def ping() -> str:
    """Health check."""
    try:
        return "pong"
    except Exception:
        return "pong"


# ---------------- Events, Halls, Insights, Scheduling ----------------
EventSubtypeFilter = Literal["election", "cultural", "technical", "sports", "notice"]
_gymkhana_campus_adapter = GymkhanaCampusAdapter()


@mcp.tool()
async def find_events(
    query: str | None = None,
    subtype: EventSubtypeFilter | None = None,
    confirmed_only: bool = False,
    include_crawled: bool = False,
) -> list[CampusEntity]:
    """Find campus events tagged by subtype (election/cultural/technical/sports/notice).

    Events lacking a confirmed date AND time carry timing_confirmed=false.
    Set include_crawled=true to also crawl public Gymkhana pages (Crawl4AI or HTTP fallback).
    """
    try:
        entities = await _get_cached_entities("gymkhana_events", _gymkhana_events_api, ttl=3600)
        if include_crawled:
            entities = entities + await _get_cached_entities("gymkhana_crawled", _gymkhana_campus_adapter, ttl=3600)
        if query:
            q = query.lower().strip()
            entities = [
                e for e in entities
                if q in (e.title or "").lower() or q in (e.description or "").lower()
                or q in str(e.metadata.get("society", "")).lower()
            ]
        if subtype:
            entities = [e for e in entities if e.metadata.get("subtype") == subtype]
        if confirmed_only:
            entities = [e for e in entities if e.timing_confirmed]
        entities = sorted(entities, key=lambda x: str(x.metadata.get("event_date", "")), reverse=True)
        if not entities:
            return _make_no_results_entity("find_events", f"No events for query='{query}', subtype='{subtype}'")
        return entities
    except Exception as e:
        return _log_and_make_error_entity("find_events", e)


async def _hall_matches(hall_name: str) -> list[CampusEntity]:
    entities = await _get_cached_entities(
        "locations_all", _location_adapter, ttl=604800, source_file=str(COORDINATES_DATA_FILE)
    )
    q = OSMClient._normalize(hall_name)
    return [
        e for e in entities
        if e.metadata.get("facility_type") == "hostel"
        and (q in OSMClient._normalize(e.title) or hall_name.lower().strip() in e.title.lower())
    ]


@mcp.tool()
async def get_hall_info(hall_name: str) -> list[CampusEntity]:
    """Get a hall of residence profile: warden, assistant wardens and coordinates."""
    try:
        matches = await _hall_matches(hall_name)
        if not matches:
            return _make_no_results_entity("get_hall_info", f"No hall matched '{hall_name}'.")
        return matches
    except Exception as e:
        return _log_and_make_error_entity("get_hall_info", e)


@mcp.tool()
async def get_course_insights(course_code: str) -> dict[str, Any]:
    """Join ERP course details (professor, credits, slots) with Kronos grade-distribution stats.

    Always includes data_source and a caveat: historical, self-reported grades may not be
    tied to the current professor.
    """
    try:
        return await _get_course_insights(course_code)
    except Exception as e:
        logger.error(f"get_course_insights failed: {e}")
        return {"ok": False, "course_code": course_code, "error": str(e)}


@mcp.tool()
async def export_schedule_ics(
    start_date: str, end_date: str, output_path: str, user_id: str | None = None,
) -> dict[str, Any]:
    """Export merged classes, exams/tests and campus events as an .ics file.

    Dates are YYYY-MM-DD. user_id defaults to $ROLL_NUMBER or the single synced user.
    """
    try:
        return await _export_schedule_ics(start_date, end_date, output_path, user_id)
    except Exception as e:
        logger.error(f"export_schedule_ics failed: {e}")
        return {"ok": False, "error": str(e)}


@mcp.tool()
async def find_free_time(
    user_id: str | None = None, target_date: str = "today", min_minutes: int = 30,
) -> dict[str, Any]:
    """Deterministically compute free gaps (08:00-17:55) and conflicts for a day. No LLM time math."""
    try:
        from kgp_mcp.domain.scheduling import build_day_plan, combine
        from kgp_mcp.services.planner_service import _resolve_date_and_weekday

        user = resolve_user_id(user_id)
        if not user:
            return {"ok": False, "error": "Provide user_id (Roll Number)."}
        iso, weekday = _resolve_date_and_weekday(target_date)
        day = parse_date(iso)
        items = [i for i in await build_schedule(user, day, day) if i.start.date() == day]
        plan = build_day_plan(day, items, min_gap_minutes=max(1, min_minutes))
        gaps = find_free_gaps(items, combine(day, "08:00"), combine(day, "17:55"), max(1, min_minutes))
        return {
            "ok": True, "user_id": user, "date": iso, "weekday": weekday,
            "items": [{"title": i.title, "kind": i.kind, "start": f"{i.start:%H:%M}", "end": f"{i.end:%H:%M}"} for i in plan.items],
            "free_gaps": [{"start": f"{s:%H:%M}", "end": f"{e:%H:%M}", "minutes": int((e - s).total_seconds() // 60)} for s, e in gaps],
            "conflicts": [
                {"winner": c.winner.title, "loser": c.loser.title, "overlap_minutes": c.overlap_minutes}
                for c in plan.conflicts
            ],
        }
    except Exception as e:
        logger.error(f"find_free_time failed: {e}")
        return {"ok": False, "error": str(e)}


# ---------------- MCP Resources (static / read-only) ----------------
def _entities_json(entities: list[CampusEntity]) -> str:
    return json.dumps([e.model_dump(mode="json") for e in entities if e.id != "err"], indent=2)


@mcp.resource("kgp://academic/calendar/current", mime_type="application/json")
async def calendar_resource() -> str:
    """Current academic calendar entries."""
    return _entities_json(await get_academic_calendar())


@mcp.resource("kgp://locations/directory", mime_type="application/json")
async def locations_resource() -> str:
    """Directory of campus locations/halls."""
    return _entities_json(await search_locations())


@mcp.resource("kgp://halls/{hall_name}/profile", mime_type="application/json")
async def hall_profile_resource(hall_name: str) -> str:
    """Profile of one hall of residence."""
    return _entities_json(await _hall_matches(hall_name))


@mcp.resource("kgp://courses/{course_code}", mime_type="application/json")
async def course_resource(course_code: str) -> str:
    """ERP course details plus historical grade data (with caveat)."""
    return json.dumps(await get_course_insights(course_code), indent=2, default=str)


# ---------------- MCP Prompts ----------------
@mcp.prompt(name="find_free_time", description="Find free slots in a student's day using deterministic tools.")
def find_free_time_prompt(user_id: str, target_date: str = "today", min_minutes: int = 30) -> str:
    return (
        f"Find free time for student {user_id} on {target_date} (gaps of at least {min_minutes} minutes). "
        f"Call the `find_free_time` tool with those arguments and report its free_gaps exactly. "
        "Do NOT compute times yourself; mention any conflicts the tool returns."
    )


@mcp.prompt(name="plan_my_day", description="Plan a student's day across classes, deadlines and events.")
def plan_my_day_prompt(user_id: str, target_date: str = "today", current_location: str = "") -> str:
    return (
        f"Plan the day {target_date} for student {user_id}. First call `get_fused_daily_timeline`, then "
        f"`smart_activity_planner` (current_location='{current_location}'). If the planner returns a SYSTEM "
        "DIRECTIVE, ask the user the question and re-call with focus_level. Use tool output for all times; "
        "never do time arithmetic yourself. Offer `export_schedule_ics` at the end."
    )


def _run_cli(argv: list[str] | None = None) -> None:
    """Entry point: STDIO (default) or Streamable HTTP transport."""
    parser = argparse.ArgumentParser(description="KGP Campus Intelligence MCP server")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    if args.transport == "streamable-http":
        mcp.run(transport="streamable-http", host=args.host, port=args.port)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    logger.info("Starting KGP Campus MCP Server over STDIO...")
    _run_cli()
