"""WIMP ("Where Is My Prof?") Adapter for MetaKGP faculty offices & schedule slots.

Supports live WIMP API (WIMP_API_URL) or local/sample JSON fixtures.
"""
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from kgp_mcp.adapters.base import SourceAdapter, parse_json_response
from kgp_mcp.infrastructure.database import ROOT_DIR, normalize_time_24h
from kgp_mcp.models.campus_entity import CampusEntity

logger = logging.getLogger(__name__)

DEFAULT_WIMP_API_URL = "https://wimp.metakgp.org/api/professors"
DEFAULT_DATA_PATH = ROOT_DIR / "data" / "wimp_professors.json"
SAMPLE_DATA_PATH = ROOT_DIR / "samples" / "wimp_professors.json"

WIMPFetcher = Callable[[str], Awaitable[Any]]


async def _default_wimp_fetcher(url: str) -> Any:
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        resp = await client.get(url, headers={"User-Agent": "KGP-Campus-MCP/0.2"})
        resp.raise_for_status()
        return parse_json_response(resp, "WIMP")


class WIMPAdapter(SourceAdapter):
    """Adapter for MetaKGP WIMP professor offices, departments, and schedule slots."""

    DEFAULT_TTL = 86400

    def __init__(
        self,
        api_url: str | None = None,
        data_path: Path | None = None,
        http_fetcher: WIMPFetcher | None = None,
        use_live: bool | None = None,
    ):
        env_url = os.getenv("WIMP_API_URL", "").strip()
        self.api_url = api_url or env_url or DEFAULT_WIMP_API_URL
        self.data_path = data_path or (DEFAULT_DATA_PATH if DEFAULT_DATA_PATH.exists() else SAMPLE_DATA_PATH)
        self.http_fetcher = http_fetcher or _default_wimp_fetcher
        self.use_live = use_live if use_live is not None else bool(env_url or http_fetcher is not None)
        self.last_source_type: str = "uninitialized"
        self.last_fetch: str | None = None
        self.last_error: str | None = None

    def _load_fixture(self) -> list[dict[str, Any]]:
        if not self.data_path.exists():
            return []
        raw = json.loads(self.data_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw = raw.get("professors") or raw.get("faculty") or []
        return [r for r in raw if isinstance(r, dict)]

    async def fetch(self, query: str = "", **kwargs: Any) -> list[dict[str, Any]]:
        self.last_error = None
        q = (query or "").strip().lower()
        if self.use_live:
            try:
                payload = await self.http_fetcher(self.api_url)
                items = payload if isinstance(payload, list) else (payload.get("professors") or [])
                if items:
                    self.last_source_type = "live"
                    self.last_fetch = datetime.now(timezone.utc).isoformat()
                    live_records = [r for r in items if isinstance(r, dict)]
                    if q:
                        live_records = [
                            r for r in live_records
                            if q in str(r.get("name") or "").lower()
                            or q in str(r.get("department") or "").lower()
                            or q in str(r.get("department_code") or "").lower()
                            or q in str(r.get("office") or "").lower()
                            or any(q in str(a).lower() for a in (r.get("research_areas") or []))
                        ]
                    return live_records
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning(f"[WIMP] Live API failed ({exc}); falling back to local fixture.")

        records = self._load_fixture()
        if q:
            records = [
                r for r in records
                if q in str(r.get("name") or "").lower()
                or q in str(r.get("department") or "").lower()
                or q in str(r.get("department_code") or "").lower()
                or q in str(r.get("office") or "").lower()
                or any(q in str(a).lower() for a in (r.get("research_areas") or []))
            ]
        self.last_source_type = "fixture"
        self.last_fetch = datetime.now(timezone.utc).isoformat()
        return records

    async def parse(self, raw: list[dict[str, Any]]) -> list[CampusEntity]:
        entities: list[CampusEntity] = []
        for item in raw:
            entity = self.to_campus_entity(item)
            if entity is not None:
                entities.append(entity)
        return entities

    def to_campus_entity(self, parsed: dict[str, Any]) -> CampusEntity | None:
        name = str(parsed.get("name") or "").strip()
        if not name:
            return None
        dept = str(parsed.get("department") or "").strip()
        dept_code = str(parsed.get("department_code") or "").strip().upper()
        office = str(parsed.get("office") or "Not listed").strip()
        building = str(parsed.get("building") or dept or "Campus").strip()
        email = str(parsed.get("email") or "").strip()
        research = [str(r) for r in (parsed.get("research_areas") or [])]
        raw_slots = parsed.get("schedule_slots") or []
        slots = [
            {
                "day": str(s.get("day") or "").strip().capitalize(),
                "start": normalize_time_24h(s.get("start")),
                "end": normalize_time_24h(s.get("end")),
                "room": str(s.get("room") or "").strip(),
                "course_code": str(s.get("course_code") or "").strip().upper(),
            }
            for s in raw_slots
            if isinstance(s, dict)
        ]

        safe_name = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
        slug = f"{safe_name}_{dept_code.lower()}" if dept_code else safe_name
        slot_summary = "; ".join(f"{s['day']} {s['start']}-{s['end']} ({s['room']})" for s in slots)
        desc_parts = [f"Office: {office} ({building})"]
        if dept:
            desc_parts.append(f"Dept: {dept}")
        if email:
            desc_parts.append(f"Email: {email}")
        if slot_summary:
            desc_parts.append(f"Classes: {slot_summary}")

        return CampusEntity(
            id=f"wimp:{slug}",
            entity_type="faculty",
            title=name[:200],
            description=" | ".join(desc_parts)[:2000],
            source_url="https://wimp.metakgp.org/" if self.last_source_type == "live" else f"local:{self.data_path.name}",
            source_priority=75 if self.last_source_type == "live" else 60,
            confidence=0.9 if self.last_source_type == "live" else 0.85,
            metadata={
                "department_code": dept_code,
                "department_name": dept,
                "office": office,
                "building": building,
                "email": email,
                "research_areas": research,
                "schedule_slots": slots,
                "source_type": self.last_source_type,
            },
        )
