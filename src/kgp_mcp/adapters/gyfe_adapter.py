"""GYFE ("Get Your Fucking Electives") Adapter for IIT KGP elective browsing.

Supports live GYFE API (GYFE_API_URL) or local/sample elective catalog fixtures.
Results can be cross-linked with Kronos/ERP grade insights via insights_service.
"""
import json
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from kgp_mcp.adapters.base import SourceAdapter, parse_json_response
from kgp_mcp.infrastructure.database import ROOT_DIR
from kgp_mcp.models.campus_entity import CampusEntity

logger = logging.getLogger(__name__)

DEFAULT_GYFE_API_URL = "https://gyfe.metakgp.org/api/courses"
DEFAULT_DATA_PATH = ROOT_DIR / "data" / "gyfe_electives.json"
SAMPLE_DATA_PATH = ROOT_DIR / "samples" / "gyfe_electives.json"

GYFEFetcher = Callable[[str], Awaitable[Any]]


async def _default_gyfe_fetcher(url: str) -> Any:
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        resp = await client.get(url, headers={"User-Agent": "KGP-Campus-MCP/0.2"})
        resp.raise_for_status()
        return parse_json_response(resp, "GYFE")


class GYFEAdapter(SourceAdapter):
    """Adapter for browsing IIT KGP electives by department, slot, and keyword."""

    DEFAULT_TTL = 86400

    def __init__(
        self,
        api_url: str | None = None,
        data_path: Path | None = None,
        http_fetcher: GYFEFetcher | None = None,
        use_live: bool | None = None,
    ):
        env_url = os.getenv("GYFE_API_URL", "").strip()
        self.api_url = api_url or env_url or DEFAULT_GYFE_API_URL
        self.data_path = data_path or (DEFAULT_DATA_PATH if DEFAULT_DATA_PATH.exists() else SAMPLE_DATA_PATH)
        self.http_fetcher = http_fetcher or _default_gyfe_fetcher
        self.use_live = use_live if use_live is not None else bool(env_url or http_fetcher is not None)
        self.last_source_type: str = "uninitialized"
        self.last_fetch: str | None = None
        self.last_error: str | None = None

    def _load_fixture(self) -> list[dict[str, Any]]:
        if not self.data_path.exists():
            return []
        raw = json.loads(self.data_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw = raw.get("courses") or raw.get("electives") or []
        return [r for r in raw if isinstance(r, dict)]

    async def fetch(self, query: str = "", **kwargs: Any) -> list[dict[str, Any]]:
        self.last_error = None
        q = (query or "").strip().lower()
        if self.use_live:
            try:
                payload = await self.http_fetcher(self.api_url)
                items = payload if isinstance(payload, list) else (payload.get("courses") or payload.get("electives") or [])
                if items:
                    self.last_source_type = "live"
                    self.last_fetch = datetime.now(timezone.utc).isoformat()
                    live_records = [r for r in items if isinstance(r, dict)]
                    if q:
                        live_records = [
                            r for r in live_records
                            if q in str(r.get("course_code") or r.get("code") or "").lower()
                            or q in str(r.get("title") or r.get("name") or "").lower()
                            or q in str(r.get("department") or "").lower()
                            or q in str(r.get("slot") or "").lower()
                            or q in str(r.get("description") or "").lower()
                        ]
                    return live_records
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning(f"[GYFE] Live API failed ({exc}); falling back to local fixture.")

        records = self._load_fixture()
        if q:
            records = [
                r for r in records
                if q in str(r.get("course_code") or r.get("code") or "").lower()
                or q in str(r.get("title") or r.get("name") or "").lower()
                or q in str(r.get("department") or "").lower()
                or q in str(r.get("slot") or "").lower()
                or q in str(r.get("description") or "").lower()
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
        code = str(parsed.get("course_code") or parsed.get("code") or "").strip().upper()
        title = str(parsed.get("title") or parsed.get("name") or "").strip()
        if not code or not title:
            return None
        dept = str(parsed.get("department") or code[:2]).strip().upper()
        credits = str(parsed.get("credits") or "").strip()
        ltp = str(parsed.get("ltp") or "").strip()
        slot = str(parsed.get("slot") or "").strip().upper()
        elective_type = str(parsed.get("elective_type") or "Elective").strip()
        prereqs = str(parsed.get("prerequisites") or "None").strip()
        professor = str(parsed.get("professor") or "").strip()
        summary = str(parsed.get("description") or "").strip()

        desc_parts = [f"[{dept}] {code} ({elective_type})"]
        if slot:
            desc_parts.append(f"Slot: {slot}")
        if credits:
            desc_parts.append(f"Credits: {credits}")
        if professor:
            desc_parts.append(f"Prof: {professor}")
        if summary:
            desc_parts.append(summary)

        return CampusEntity(
            id=f"elective:{code.lower()}",
            entity_type="course",
            title=f"{code}: {title}"[:200],
            description=" | ".join(desc_parts)[:2000],
            source_url="https://gyfe.metakgp.org/" if self.last_source_type == "live" else f"local:{self.data_path.name}",
            source_priority=70 if self.last_source_type == "live" else 55,
            confidence=0.9 if self.last_source_type == "live" else 0.85,
            metadata={
                "course_code": code,
                "course_title": title,
                "department": dept,
                "credits": credits,
                "ltp": ltp,
                "slot": slot,
                "elective_type": elective_type,
                "prerequisites": prereqs,
                "professor": professor,
                "insights_resource": f"kgp://courses/{code}",
                "source_type": self.last_source_type,
            },
        )
