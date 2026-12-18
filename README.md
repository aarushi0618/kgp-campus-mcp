# KGP Campus Intelligence MCP Server

A protocol-native [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server exposing IIT Kharagpur campus intelligence—academics, ERP timetables, Kronos grade insights, faculty, halls/locations, Gymkhana societies & events, deterministic scheduling, and `.ics` calendar export—over **STDIO** and **Streamable HTTP** transports.

## Architecture (4 Layers)

1. **Transport** (`src/kgp_mcp/server.py`) — FastMCP (MCP SDK v2) tools, resources, prompts, and STDIO / Streamable HTTP CLI.
2. **Application** (`src/kgp_mcp/services/`) — `planner_service.py`, `schedule_service.py`, `insights_service.py`.
3. **Domain** (`src/kgp_mcp/domain/`, `src/kgp_mcp/models/`) — Pure deterministic scheduling (`scheduling.py`: 24-hour interval merging, gap calculation, priority conflict detection, RFC 5545 `.ics` rendering), `CampusEntity` (with provenance fields), and extraction models.
4. **Infrastructure & Adapters** (`src/kgp_mcp/infrastructure/`, `src/kgp_mcp/adapters/`) — SQLite stores (`database.py`, `course_store.py` with FTS5, `cache.py`), `Crawl4AIAdapter` (with HTTP/BeautifulSoup/pdfplumber fallback), `GymkhanaCampusAdapter`, `GymkhanaAPIAdapter`, `KronosAdapter`, `ERPAdapter`, `AcademicAdapter`, `CalendarAdapter`, `LocationAdapter`, `FacultyAdapter`.

## MCP Primitives

### Tools (21)
- **Academics & Insights**: `search_courses`, `get_erp_timetable`, `get_course_insights`, `search_faculty`, `get_academic_calendar`
- **Events & Societies**: `find_events` (subtype-tagged with `timing_confirmed` flag + optional Crawl4AI crawl), `find_gymkhana_events`, `find_societies`, `get_technology_committee`, `get_hall_of_fame`, `get_election_info`, `get_gc_results`
- **Locations & Halls**: `search_locations`, `get_hall_info`
- **Personalized Schedule & Planning**: `get_user_schedule`, `find_free_time`, `smart_activity_planner`, `get_fused_daily_timeline`, `export_schedule_ics`
- **Unified Search & Health**: `search_all` (graceful degradation with `warnings`), `ping`

### Resources (4)
- `kgp://academic/calendar/current`
- `kgp://locations/directory`
- `kgp://halls/{hall_name}/profile`
- `kgp://courses/{course_code}`

### Prompts (2)
- `/find_free_time` — Computes deterministic free windows via `find_free_time` (never LLM time math).
- `/plan_my_day` — Orchestrates `get_fused_daily_timeline`, `smart_activity_planner`, and optional `.ics` export.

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
# Endpoint: http://127.0.0.1:8000/mcp
```

Project-level MCP client entries for both transports are provided in `.mcp.json`.

## Verification

```bash
# Run full test suite (offline, using mocked fixtures in samples/)
pytest -v

# Lint the entire repository
ruff check .

# Type-check src/
mypy src/
```
