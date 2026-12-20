"""Calendar Adapter: Fetches and parses IIT KGP academic calendar PDFs with JSON fixture fallback."""
import io
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pdfplumber
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from kgp_mcp.adapters.base import SourceAdapter
from kgp_mcp.models.campus_entity import CampusEntity

logger = logging.getLogger(__name__)
_ROOT_DIR = Path(__file__).resolve().parent.parent.parent.parent
DEFAULT_LOCAL_PDF = _ROOT_DIR / "ACADEMIC_CALENDAR_2026_27.pdf"
DEFAULT_DATA_JSON = _ROOT_DIR / "data" / "academic_calendar.json"
SAMPLE_CALENDAR_JSON = _ROOT_DIR / "samples" / "academic_calendar_2026_27.json"


def is_pdf_bytes(raw: bytes) -> bool:
    """Return True only if raw bytes start with the standard %PDF- header."""
    return bool(raw) and raw.lstrip()[:5] == b"%PDF-"


class CalendarAdapter(SourceAdapter):
    """Adapter for IIT KGP Academic Calendar (PDF based with structured JSON fallback)."""

    DEFAULT_TTL = 86400  # 24 hours — semi-static

    def __init__(
        self,
        url: str = "",
        local_pdf_path: Path | None = None,
        fallback_json_path: Path | None = None,
    ):
        self.url = url
        self.local_pdf_path = local_pdf_path if local_pdf_path is not None else DEFAULT_LOCAL_PDF
        if fallback_json_path is not None:
            self.fallback_json_path = fallback_json_path
        else:
            self.fallback_json_path = DEFAULT_DATA_JSON if DEFAULT_DATA_JSON.exists() else SAMPLE_CALENDAR_JSON
        # Regex to find the date pattern (dd.mm.yyyy or dd.mm.yyyy to dd.mm.yyyy)
        self.date_pattern = re.compile(
            r"(?P<date>\d{2}\.\d{2}\.\d{4}(?:\s*to\s*\d{2}\.\d{2}\.\d{4})?)"
        )

    def _load_json_fixture(self) -> list[CampusEntity]:
        if not self.fallback_json_path or not self.fallback_json_path.exists():
            return []
        try:
            raw = json.loads(self.fallback_json_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning(f"Failed to read calendar JSON fixture {self.fallback_json_path}: {exc}")
            return []
        if isinstance(raw, dict):
            raw = raw.get("entries") or raw.get("calendar") or []
        entities: list[CampusEntity] = []
        for item in raw:
            if not isinstance(item, dict) or not item.get("date") or not item.get("event"):
                continue
            entity = self.to_campus_entity(item)
            entity.source_url = f"local:{self.fallback_json_path.name}"
            if item.get("category"):
                entity.metadata["category"] = str(item["category"]).strip().lower()
            entities.append(entity)
        return entities

    async def get_entities(self, query: str = "", **kwargs: Any) -> list[CampusEntity]:
        """Fetch and parse calendar PDF, falling back to local PDF and then structured JSON fixture."""
        self.last_error = None
        # 1. Live PDF fetch
        if self.url:
            try:
                raw = await self.fetch(query=query, **kwargs)
                entities = await self.parse(raw)
                if entities:
                    self.last_source_type = "live"
                    self.last_fetch = datetime.now(timezone.utc).isoformat()
                    return self._filter_by_query(entities, query)
                self.last_error = "Remote calendar PDF yielded 0 text entries."
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning(f"Remote calendar fetch/parse failed ({exc}); trying local fallbacks.")

        # 2. Local PDF fallback
        if self.local_pdf_path and self.local_pdf_path.exists():
            try:
                local_bytes = self.local_pdf_path.read_bytes()
                if is_pdf_bytes(local_bytes):
                    entities = await self.parse(local_bytes)
                    if entities:
                        self.last_source_type = "fixture"
                        self.last_fetch = datetime.now(timezone.utc).isoformat()
                        return self._filter_by_query(entities, query)
                    logger.warning(
                        f"Local PDF {self.local_pdf_path} yielded 0 text entries (may be scanned/image-based)."
                    )
                else:
                    logger.warning(f"Local file {self.local_pdf_path} is not a valid PDF (missing %PDF- header).")
            except Exception as exc:
                logger.warning(f"Local PDF parse failed ({exc}); falling back to JSON fixture.")

        # 3. Structured JSON fixture fallback
        fixture_entities = self._load_json_fixture()
        if fixture_entities:
            self.last_source_type = "fixture"
            self.last_fetch = datetime.now(timezone.utc).isoformat()
            return self._filter_by_query(fixture_entities, query)

        return []

    @staticmethod
    def _filter_by_query(entities: list[CampusEntity], query: str) -> list[CampusEntity]:
        q = (query or "").strip().lower()
        if not q:
            return entities
        return [
            e for e in entities
            if q in (e.title or "").lower()
            or q in (e.description or "").lower()
            or q in str(e.metadata.get("category", "")).lower()
        ]

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type(httpx.HTTPError),
        reraise=True,
    )
    async def fetch(self, query: str = "", **kwargs: Any) -> bytes:
        """Download the PDF asynchronously with retries and validate the %PDF- header."""
        if not self.url:
            raise ValueError("No URL provided for CalendarAdapter")

        logger.info(f"Fetching calendar PDF from {self.url}")
        async with httpx.AsyncClient(follow_redirects=True) as client:
            response = await client.get(self.url, timeout=30.0)
            response.raise_for_status()
            content = response.content
            if not is_pdf_bytes(content):
                ct = response.headers.get("content-type", "unknown")
                raise ValueError(
                    f"Remote calendar URL did not return a valid PDF (missing %PDF- header; content-type='{ct}')"
                )
            return content

    async def parse(self, raw: bytes) -> list[CampusEntity]:
        """Parse validated PDF bytes into CampusEntity objects."""
        if not is_pdf_bytes(raw):
            raise ValueError("Invalid PDF payload: missing %PDF- header")

        entities: list[CampusEntity] = []
        with pdfplumber.open(io.BytesIO(raw)) as pdf:
            for page in pdf.pages:
                # Strategy 1: Extract tables
                tables = page.extract_tables()
                if tables:
                    for table in tables:
                        for row in table:
                            if row:
                                combined_text = " ".join([str(cell) for cell in row if cell])
                                entity = self._parse_line(combined_text)
                                if entity:
                                    entities.append(entity)
                else:
                    # Strategy 2: Fallback to raw text
                    text = page.extract_text()
                    if text:
                        for line in text.split("\n"):
                            entity = self._parse_line(line)
                            if entity:
                                entities.append(entity)

        logger.info(f"Parsed {len(entities)} calendar entries.")
        return entities

    def _parse_line(self, line: str) -> CampusEntity | None:
        """Extract event, date, and day from a single messy string."""
        line = line.replace("\n", " ").strip()
        if not line or "SI. No." in line or "EVENT" in line or len(line) < 15:
            return None

        match = self.date_pattern.search(line)
        if not match:
            return None

        date_str = match.group("date").strip()
        event_part = line[:match.start()].strip()
        day_part = line[match.end():].strip()

        event = re.sub(r'^[\d\(\)a-z\.]+\s*', '', event_part)
        day = day_part.strip(" ()-")

        if not event or not day:
            return None

        return self.to_campus_entity({
            "date": date_str,
            "day": day,
            "event": event,
        })

    def to_campus_entity(self, parsed: dict) -> CampusEntity:
        """Map parsed data to the standard CampusEntity schema."""
        safe_date = re.sub(r'[^a-zA-Z0-9]', '_', parsed['date'])

        return CampusEntity(
            id=f"calendar:{safe_date}",
            entity_type="calendar_entry",
            title=parsed["event"],
            description=f"{parsed['event']} on {parsed['date']} ({parsed['day']})",
            source_url=self.url or "local_pdf",
            metadata={
                "date": parsed["date"],
                "day": parsed["day"],
                "raw_event": parsed["event"],
            },
        )
