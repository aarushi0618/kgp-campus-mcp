"""Gymkhana HTML Adapter: LLM-based extraction for JS-rendered pages."""
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup
from tenacity import retry, stop_after_attempt, wait_exponential

from kgp_mcp.adapters.base import SourceAdapter
from kgp_mcp.adapters.crawl4ai_adapter import Crawl4AIAdapter
from kgp_mcp.adapters.event_utils import classify_event_subtype
from kgp_mcp.infrastructure.llm_extractor import LLMExtractor
from kgp_mcp.models.campus_entity import CampusEntity, EntityType
from kgp_mcp.models.extraction import EventEntity, NoticeEntity

logger = logging.getLogger(__name__)


class GymkhanaHTMLAdapter(SourceAdapter):
    """Config-driven LLM adapter for any Gymkhana HTML page."""

    def __init__(
        self,
        url: str,
        entity_type: EntityType,
        schema_description: str,
        example_json: str,
        ttl: int,
        tag: str,
    ):
        self.url = url
        self.entity_type = entity_type
        self.schema_description = schema_description
        self.example_json = example_json
        self.DEFAULT_TTL = ttl
        self.tag = tag
        self.extractor = LLMExtractor()

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        reraise=True,
    )
    async def fetch(self, query: str = "", **kwargs: Any) -> str:
        if self.tag == "societies":
            fallback_path = Path(__file__).resolve().parent.parent.parent.parent / "data" / "societies_dump.json"
            if fallback_path.exists():
                self.last_source_type = "fixture"
                self.last_fetch = datetime.now(timezone.utc).isoformat()
                return ""
        logger.info(f"[{self.tag}] Fetching {self.url}")
        async with httpx.AsyncClient() as client:
            r = await client.get(
                self.url,
                timeout=20.0,
                follow_redirects=True,
                headers={"User-Agent": "KGP-Campus-MCP/0.1 (educational)"},
            )
            r.raise_for_status()
            self.last_source_type = "live"
            self.last_fetch = datetime.now(timezone.utc).isoformat()
            return r.text

    async def parse(self, raw: str) -> list[CampusEntity]:
        # 1. FAST PATH: If tag is societies, load from JSON dump (No LLM needed)
        if self.tag == "societies":
            fallback_path = Path(__file__).resolve().parent.parent.parent.parent / "data" / "societies_dump.json"
            if fallback_path.exists():
                logger.info(f"[{self.tag}] Loading societies from JSON dump.")
                with open(fallback_path, encoding="utf-8") as f:
                    items = json.load(f)
                    return [e for e in (self.to_campus_entity(item) for item in items) if e]
            else:
                logger.warning(f"[{self.tag}] JSON dump not found. Run scripts/sync_societies.py")
                return []

        # 2. SLOW PATH: Use LLM for other pages (Awards, GC results, etc.)
        soup = BeautifulSoup(raw, "html.parser")
        for tag in soup.find_all(["script", "style", "nav", "footer", "header"]):
            tag.decompose()
        text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))

        items = await self.extractor.extract(
            raw_text=text,
            schema_description=self.schema_description,
            example_json=self.example_json,
        )

        entities = []
        for item in items:
            e = self.to_campus_entity(item)
            if e:
                entities.append(e)
        return entities

    def to_campus_entity(self, item: dict) -> CampusEntity | None:
        title = (
            item.get("name") or item.get("title")
            or item.get("event") or item.get("society") or ""
        ).strip()
        if not title:
            return None

        uid = uuid.uuid4().hex[:8]
        safe_title = re.sub(r"[^a-zA-Z0-9]", "_", title[:30])
        safe_id = f"{self.tag}_{uid}_{safe_title}"[:80]

        desc_parts = []
        for k, v in item.items():
            if k in ("name", "title", "event", "society") or v is None:
                continue
            desc_parts.append(f"{k}: {v}")
        description = " | ".join(desc_parts)[:500]

        return CampusEntity(
            id=f"{self.tag}:{safe_id}",
            entity_type=self.entity_type,
            title=title[:200],
            description=description,
            source_url=self.url,
            metadata={"source_tag": self.tag, **item},
        )


# --------------------------------------------------------------------------
# Section-aware public-page crawler (elections, events, notices, results)
# --------------------------------------------------------------------------
GYMKHANA_CRAWL_SECTIONS: dict[str, dict[str, str | None]] = {
    "events": {"path": "/events", "model": "event", "subtype": None},
    "elections": {"path": "/elections", "model": "event", "subtype": "election"},
    "notices": {"path": "/notices", "model": "notice", "subtype": None},
    "results": {"path": "/results", "model": "notice", "subtype": None},
}


class GymkhanaCampusAdapter(SourceAdapter):
    """Crawls public Gymkhana pages via Crawl4AIAdapter and tags subtypes / timing confirmation."""

    DEFAULT_TTL = 3600

    def __init__(
        self,
        base_url: str = "https://gymkhana.iitkgp.ac.in",
        sections: list[str] | None = None,
        http_fetcher: Callable[[str], Awaitable[str]] | None = None,
        use_crawl4ai: bool | None = None,
        max_pages: int = 3,
        delay_seconds: float = 0.5,
    ):
        self.base_url = base_url.rstrip("/")
        self.crawlers: dict[str, Crawl4AIAdapter] = {}
        for name in sections or list(GYMKHANA_CRAWL_SECTIONS):
            cfg = GYMKHANA_CRAWL_SECTIONS[name]
            self.crawlers[name] = Crawl4AIAdapter(
                seed_url=f"{self.base_url}{cfg['path']}",
                query=f"{name}, upcoming events, society notices, results, elections",
                model=EventEntity if cfg["model"] == "event" else NoticeEntity,
                mode="discovery",
                max_pages=max_pages,
                http_fetcher=http_fetcher,
                use_crawl4ai=use_crawl4ai,
                delay_seconds=delay_seconds,
            )

    async def fetch(self, query: str = "", **kwargs: Any) -> dict[str, list[dict[str, Any]]]:
        raw: dict[str, list[dict[str, Any]]] = {}
        for name, crawler in self.crawlers.items():
            try:
                raw[name] = await crawler.fetch(query=query)
                self.last_source_type = crawler.last_source_type
                self.last_fetch = crawler.last_fetch
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning(f"[gymkhana-crawl:{name}] fetch failed: {exc}")
        if not raw:
            raise RuntimeError("All Gymkhana sections failed to fetch.")
        return raw

    async def parse(self, raw: dict[str, list[dict[str, Any]]]) -> list[CampusEntity]:
        entities: dict[str, CampusEntity] = {}
        for name, pages in raw.items():
            forced = GYMKHANA_CRAWL_SECTIONS[name]["subtype"]
            for entity in await self.crawlers[name].parse(pages):
                tagged = self.to_campus_entity(entity)
                if tagged is None:
                    continue
                tagged.metadata["section"] = name
                if forced:
                    tagged.metadata["subtype"] = forced
                entities[tagged.id] = tagged
        return list(entities.values())

    def to_campus_entity(self, parsed: CampusEntity) -> CampusEntity | None:
        """Ensure subtype tagging and flag events lacking a confirmed date AND time."""
        if parsed.entity_type == "event":
            meta = parsed.metadata
            meta.setdefault("subtype", classify_event_subtype(parsed.title, parsed.description))
            parsed.timing_confirmed = bool(meta.get("event_date") and meta.get("event_time"))
        return parsed
