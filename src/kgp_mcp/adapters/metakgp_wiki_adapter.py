"""MetaKGP Wiki Adapter: campus knowledge (halls, room codes, societies, canteens, facilities).

Supports live MediaWiki API (https://wiki.metakgp.org/api.php) when configured via
METAKGP_WIKI_API_URL or use_live=True, with automatic fallback to local/sample JSON fixtures.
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
from kgp_mcp.infrastructure.database import ROOT_DIR
from kgp_mcp.models.campus_entity import CampusEntity

logger = logging.getLogger(__name__)

DEFAULT_WIKI_API_URL = "https://wiki.metakgp.org/api.php"
DEFAULT_DATA_PATH = ROOT_DIR / "data" / "metakgp_wiki.json"
SAMPLE_DATA_PATH = ROOT_DIR / "samples" / "metakgp_wiki.json"

JsonFetcher = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


async def _default_json_fetcher(url: str, params: dict[str, Any]) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        resp = await client.get(url, params=params, headers={"User-Agent": "KGP-Campus-MCP/0.2"})
        resp.raise_for_status()
        data = parse_json_response(resp, "MetaKGPWiki")
        return data if isinstance(data, dict) else {}


class MetaKGPWikiAdapter(SourceAdapter):
    """Adapter for MetaKGP Wiki campus articles and room/facility knowledge."""

    DEFAULT_TTL = 86400

    def __init__(
        self,
        api_url: str | None = None,
        data_path: Path | None = None,
        http_fetcher: JsonFetcher | None = None,
        use_live: bool | None = None,
    ):
        env_url = os.getenv("METAKGP_WIKI_API_URL", "").strip()
        self.api_url = api_url or env_url or DEFAULT_WIKI_API_URL
        self.data_path = data_path or (DEFAULT_DATA_PATH if DEFAULT_DATA_PATH.exists() else SAMPLE_DATA_PATH)
        self.http_fetcher = http_fetcher or _default_json_fetcher
        self.use_live = use_live if use_live is not None else bool(env_url or http_fetcher is not None)
        self.last_source_type: str = "uninitialized"
        self.last_fetch: str | None = None
        self.last_error: str | None = None

    def _load_fixture(self) -> list[dict[str, Any]]:
        if not self.data_path.exists():
            return []
        raw = json.loads(self.data_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw = raw.get("articles") or raw.get("pages") or []
        return [r for r in raw if isinstance(r, dict)]

    async def fetch(self, query: str = "", limit: int = 20, **kwargs: Any) -> list[dict[str, Any]]:
        """Fetch wiki entries from MediaWiki API (if enabled) or local fixture."""
        self.last_error = None
        q = (query or "").strip()
        if self.use_live:
            try:
                params: dict[str, Any] = {
                    "action": "query",
                    "format": "json",
                    "list": "search",
                    "srsearch": q or "IIT Kharagpur",
                    "srlimit": min(max(limit, 1), 50),
                }
                payload = await self.http_fetcher(self.api_url, params)
                hits = payload.get("query", {}).get("search", [])
                if hits:
                    self.last_source_type = "live"
                    self.last_fetch = datetime.now(timezone.utc).isoformat()
                    return [
                        {
                            "topic": str(h.get("title") or "").strip(),
                            "slug": re.sub(r"[^a-z0-9]+", "_", str(h.get("title") or "").lower()).strip("_"),
                            "category": "wiki",
                            "room_codes": re.findall(r"\b(?:V[1-4]|F\d{3}|S\d{3}|N[CR]\d{3})\b", str(h.get("snippet") or "")),
                            "aliases": [],
                            "summary": re.sub(r"<[^>]+>", "", str(h.get("snippet") or "")).strip(),
                            "url": f"https://wiki.metakgp.org/w/{str(h.get('title') or '').replace(' ', '_')}",
                        }
                        for h in hits
                        if isinstance(h, dict) and h.get("title")
                    ]
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning(f"[MetaKGPWiki] Live API failed ({exc}); falling back to local fixture.")

        records = self._load_fixture()
        if q:
            ql = q.lower()
            records = [
                r for r in records
                if ql in str(r.get("topic") or "").lower()
                or ql in str(r.get("summary") or "").lower()
                or any(ql in str(a).lower() for a in (r.get("aliases") or []))
                or any(ql in str(rc).lower() for rc in (r.get("room_codes") or []))
            ]
        self.last_source_type = "fixture"
        self.last_fetch = datetime.now(timezone.utc).isoformat()
        return records[:limit] if q else records

    async def parse(self, raw: list[dict[str, Any]]) -> list[CampusEntity]:
        entities: list[CampusEntity] = []
        for item in raw:
            entity = self.to_campus_entity(item)
            if entity is not None:
                entities.append(entity)
        return entities

    def to_campus_entity(self, parsed: dict[str, Any]) -> CampusEntity | None:
        topic = str(parsed.get("topic") or parsed.get("title") or "").strip()
        if not topic:
            return None
        slug = str(parsed.get("slug") or re.sub(r"[^a-z0-9]+", "_", topic.lower()).strip("_"))
        summary = str(parsed.get("summary") or parsed.get("description") or "").strip()
        room_codes = [str(r) for r in (parsed.get("room_codes") or [])]
        aliases = [str(a) for a in (parsed.get("aliases") or [])]
        category = str(parsed.get("category") or "general").strip()
        url = str(parsed.get("url") or f"https://wiki.metakgp.org/w/{topic.replace(' ', '_')}")

        desc = summary
        if room_codes:
            desc = f"{summary} | Rooms: {', '.join(room_codes)}" if summary else f"Rooms: {', '.join(room_codes)}"

        return CampusEntity(
            id=f"wiki:{slug}",
            entity_type="wiki",
            title=topic[:200],
            description=desc[:2000],
            source_url=url,
            source_priority=70 if self.last_source_type == "live" else 55,
            confidence=0.9 if self.last_source_type == "live" else 0.8,
            metadata={
                "topic": topic,
                "slug": slug,
                "category": category,
                "room_codes": room_codes,
                "aliases": aliases,
                "summary": summary,
                "source_type": self.last_source_type,
            },
        )
