"""Naarad Notices Adapter for MetaKGP aggregated campus notices.

Supports live Naarad feed (NAARAD_FEED_URL) or local/sample JSON fixtures, normalizing
notices into CampusEntity (entity_type='notice') alongside Gymkhana and webhook notices.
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
from kgp_mcp.adapters.event_utils import classify_event_subtype, normalize_date
from kgp_mcp.infrastructure.database import ROOT_DIR
from kgp_mcp.models.campus_entity import CampusEntity

logger = logging.getLogger(__name__)

DEFAULT_NAARAD_FEED_URL = "https://naarad.metakgp.org/api/notices"
DEFAULT_DATA_PATH = ROOT_DIR / "data" / "naarad_notices.json"
SAMPLE_DATA_PATH = ROOT_DIR / "samples" / "naarad_notices.json"

NoticeFetcher = Callable[[str], Awaitable[Any]]


async def _default_notice_fetcher(url: str) -> Any:
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        resp = await client.get(url, headers={"User-Agent": "KGP-Campus-MCP/0.2"})
        resp.raise_for_status()
        return parse_json_response(resp, "Naarad")


class NaaradAdapter(SourceAdapter):
    """Adapter for MetaKGP Naarad campus notice feed."""

    DEFAULT_TTL = 1800

    def __init__(
        self,
        feed_url: str | None = None,
        data_path: Path | None = None,
        http_fetcher: NoticeFetcher | None = None,
        use_live: bool | None = None,
    ):
        env_url = os.getenv("NAARAD_FEED_URL", "").strip()
        self.feed_url = feed_url or env_url or DEFAULT_NAARAD_FEED_URL
        self.data_path = data_path or (DEFAULT_DATA_PATH if DEFAULT_DATA_PATH.exists() else SAMPLE_DATA_PATH)
        self.http_fetcher = http_fetcher or _default_notice_fetcher
        self.use_live = use_live if use_live is not None else bool(env_url or http_fetcher is not None)
        self.last_source_type: str = "uninitialized"
        self.last_fetch: str | None = None
        self.last_error: str | None = None

    def _load_fixture(self) -> list[dict[str, Any]]:
        if not self.data_path.exists():
            return []
        raw = json.loads(self.data_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw = raw.get("notices") or raw.get("items") or []
        return [r for r in raw if isinstance(r, dict)]

    async def fetch(self, query: str = "", **kwargs: Any) -> list[dict[str, Any]]:
        self.last_error = None
        q = (query or "").strip().lower()
        if self.use_live:
            try:
                payload = await self.http_fetcher(self.feed_url)
                items = payload if isinstance(payload, list) else (payload.get("notices") or payload.get("items") or [])
                if items:
                    self.last_source_type = "live"
                    self.last_fetch = datetime.now(timezone.utc).isoformat()
                    live_records = [r for r in items if isinstance(r, dict)]
                    if q:
                        live_records = [
                            r for r in live_records
                            if q in str(r.get("title") or "").lower()
                            or q in str(r.get("summary") or r.get("description") or "").lower()
                            or q in str(r.get("category") or "").lower()
                            or q in str(r.get("source_channel") or "").lower()
                        ]
                    return live_records
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning(f"[Naarad] Live feed failed ({exc}); falling back to local fixture.")

        records = self._load_fixture()
        if q:
            records = [
                r for r in records
                if q in str(r.get("title") or "").lower()
                or q in str(r.get("summary") or r.get("description") or "").lower()
                or q in str(r.get("category") or "").lower()
                or q in str(r.get("source_channel") or "").lower()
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
        title = str(parsed.get("title") or "").strip()
        if not title:
            return None
        raw_id = str(parsed.get("id") or re.sub(r"[^a-z0-9]+", "_", title.lower())[:40]).strip("_")
        summary = str(parsed.get("summary") or parsed.get("description") or "").strip()
        category = str(parsed.get("category") or "general").strip().lower()
        published = normalize_date(str(parsed.get("published_date") or parsed.get("date") or ""))
        channel = str(parsed.get("source_channel") or "Naarad").strip()
        url = str(parsed.get("url") or f"https://naarad.metakgp.org/notices/{raw_id}").strip()

        return CampusEntity(
            id=f"naarad:{raw_id}",
            entity_type="notice",
            title=title[:200],
            description=summary[:2000] if summary else f"{title} ({channel})",
            source_url=url,
            source_priority=75 if self.last_source_type == "live" else 60,
            confidence=0.9 if self.last_source_type == "live" else 0.85,
            timing_confirmed=bool(published),
            metadata={
                "category": category,
                "subtype": classify_event_subtype(title, summary, category),
                "published_date": published,
                "source_channel": channel,
                "source_type": self.last_source_type,
            },
        )
