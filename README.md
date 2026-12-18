# KGP Campus Intelligence MCP Server ("One Roof" Gateway)

A protocol-native [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server unifying IIT Kharagpur's public campus sources and the MetaKGP ecosystem—academics, ERP timetables, Kronos grade insights, MetaKGP Wiki, IQPS PYQs, ChillZone empty classrooms, WIMP professor locations, GYFE electives, Naarad notices, Gymkhana events, deterministic scheduling, and `.ics` calendar export—over **STDIO** and **Streamable HTTP** transports.

## Architecture (4 Layers)

1. **Transport** (`src/kgp_mcp/server.py`) — FastMCP (MCP SDK v2) tools, resources, prompts, `/health/adapters` HTTP endpoint, and STDIO / Streamable HTTP CLI.
2. **Application** (`src/kgp_mcp/services/`) — `planner_service.py`, `schedule_service.py`, `insights_service.py`.
3. **Domain** (`src/kgp_mcp/domain/`, `src/kgp_mcp/models/`) — Pure deterministic scheduling (`scheduling.py`: 24-hour interval merging, gap calculation, priority conflict detection, RFC 5545 `.ics` rendering), `CampusEntity` (with provenance fields `source_priority`, `confidence`, `timing_confirmed`, `is_stale`), and structured extraction models (`extraction.py`).
4. **Infrastructure & Adapters** (`src/kgp_mcp/infrastructure/`, `src/kgp_mcp/adapters/`) — SQLite stores (`database.py` with 24-hour `HH:MM` migration, `course_store.py` FTS5, `entity_index.py` FTS5 + adapter health telemetry, `cache.py`) and pluggable `SourceAdapter` implementations with graceful offline/fixture fallbacks.

## MCP Primitives

### Tools (28)
- **Academics & Insights**: `search_courses`, `get_erp_timetable`, `get_course_insights`, `browse_electives` (GYFE + Kronos insights cross-link), `find_pyqs` (IQPS), `search_faculty`, `find_professor` (WIMP), `get_academic_calendar`
- **MetaKGP Campus Knowledge & Rooms**: `search_campus_wiki` (MetaKGP Wiki: halls, room codes `V1`–`V4`/`F116`–`F142`, societies, canteens, facilities), `find_empty_rooms` (ChillZone), `get_campus_notices` (Naarad)
- **Events, Societies & Locations**: `find_events` (subtype-tagged with `timing_confirmed` + optional Crawl4AI crawl), `find_gymkhana_events`, `find_societies`, `get_technology_committee`, `get_hall_of_fame`, `get_election_info`, `get_gc_results`, `search_locations`, `get_hall_info`
- **Personalized Schedule & Planning**: `get_user_schedule`, `find_free_time`, `smart_activity_planner`, `get_fused_daily_timeline`, `export_schedule_ics`
- **Unified Search & Health**: `search_all` (queries all 10 enabled domains with FTS5 ranking + partial-degradation `warnings`), `get_adapter_health`, `ping`

### Resources (6)
- `kgp://academic/calendar/current`
- `kgp://locations/directory`
- `kgp://halls/{hall_name}/profile`
- `kgp://courses/{course_code}`
- `kgp://wiki/summary/{topic}`
- `kgp://health/adapters`

### Prompts (2)
- `/find_free_time` — Computes deterministic free windows via `find_free_time` (never LLM time math).
- `/plan_my_day` — Orchestrates `get_fused_daily_timeline`, `smart_activity_planner`, and optional `.ics` export.

### HTTP Health Route (Streamable HTTP Mode)
- `GET /health/adapters` — Returns JSON status, source type, entity count, and last fetch timestamp for every adapter.

## Setup & Running

### Install Dependencies
```bash
# Core dependencies
uv sync

# Optional extras
uv sync --extra crawl4ai   # Public-page automated scraping (then run: crawl4ai-setup)
uv sync --extra webhook    # FastAPI + SQLModel for cloud_webhook/
uv sync --extra cloud      # Supabase + asyncpg for cloud-backed timeline fusion
```

### Optional Environment Variables (Live MetaKGP / Cloud Endpoints)
All MetaKGP adapters default cleanly to local `data/*.json` overrides or `samples/*.json` fixtures so the server works offline out of the box. Set any of these in `.env` to enable live upstream fetches (with automatic fixture fallback on timeout/rate-limit):
- `METAKGP_WIKI_API_URL` (e.g. `https://wiki.metakgp.org/api.php`)
- `IQPS_API_URL` (e.g. `https://qp.metakgp.org/api/search`)
- `CHILLZONE_API_URL` (e.g. `https://chillzone.metakgp.org/api/rooms`)
- `WIMP_API_URL` (e.g. `https://wimp.metakgp.org/api/professors`)
- `GYFE_API_URL` (e.g. `https://gyfe.metakgp.org/api/courses`)
- `NAARAD_FEED_URL` (e.g. `https://naarad.metakgp.org/api/notices`)
- `GEMINI_API_KEY` / `GEMINI_MODEL` (optional LLM extraction)
- `SUPABASE_URL` / `SUPABASE_KEY` or `DATABASE_URL` (optional cloud webhook fusion; defaults to `cloud_webhook/webhook.db`)

### Sync Personal ERP & Load Kronos Grades
```bash
# Sync your personal ERP timetable into data/campus_cache.db (24-hour HH:MM format)
python erp_shadow_sync.py

# Optional: normalize a public MetaKGP Kronos / KGP Grades export into data/kronos_grades.json
python Scripts/load_kronos.py --input samples/kronos_grades.json
```

### Run the MCP Server

**STDIO transport (default — Claude Desktop / VS Code / Cursor):**
```bash
uv run python src/kgp_mcp/server.py
# or: kgp-campus-mcp --transport stdio
```

**Streamable HTTP transport:**
```bash
uv run python src/kgp_mcp/server.py --transport streamable-http --host 127.0.0.1 --port 8000
# MCP Endpoint:   http://127.0.0.1:8000/mcp
# Health Endpoint: http://127.0.0.1:8000/health/adapters
```

Project-level MCP client entries for both transports are configured in `.mcp.json`.

## Verification

```bash
# Run full test suite (offline, using sample fixtures in samples/)
pytest -v

# Lint the entire repository
ruff check .

# Type-check src/
mypy src/
```
