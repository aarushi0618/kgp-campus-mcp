"""Crawl4AI adapter for PUBLIC campus pages (Gymkhana, notices, public curriculum pages).

* Discovery mode: finds relevant pages from a seed URL + query using Crawl4AI's
  ``AdaptiveCrawler`` (fallback: link scoring with requests-style HTTP + BeautifulSoup).
* Extraction mode: ``LLMExtractionStrategy`` (or a cached CSS schema) returning Pydantic
  models (EventEntity / NoticeEntity / CourseEntity). Fallback: heuristic BeautifulSoup /
  pdfplumber extraction so nothing breaks without Chromium/Playwright.

This adapter must never be pointed at authenticated ERP pages - use erp_shadow_sync.py
for personal ERP data. A URL guard enforces this.
"""
import asyncio
import hashlib
import importlib.util
import io
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel, ValidationError

from kgp_mcp.adapters.base import SourceAdapter
from kgp_mcp.adapters.event_utils import classify_event_subtype, normalize_date, normalize_time
from kgp_mcp.models.campus_entity import CampusEntity
from kgp_mcp.models.extraction import CourseEntity, EventEntity, NoticeEntity

logger = logging.getLogger(__name__)

HttpFetcher = Callable[[str], Awaitable[str]]
CrawlMode = Literal["discovery", "extraction"]

ALLOWED_HOST_SUFFIXES = ("iitkgp.ac.in", "iitkgp.ernet.in")
_ERP_PUBLIC_PATH = re.compile(r"curricul|syllab|public|brochure", re.I)
_BLOCK_CLASS = re.compile(r"event|notice|post|card|news|item|announce", re.I)
_COURSE_CODE = re.compile(r"\b([A-Z]{2}\d{5})\b")
_VENUE = re.compile(r"(?i:venue|location)\s*[:\-]\s*([^\n|;]{2,60})|\bat\s+((?:[A-Z][\w&'.-]*\s?){1,5}(?:Hall|Auditorium|Complex|Library|Ground|Room|Lab)\b)")


def crawl4ai_available() -> bool:
    """True when the optional ``crawl4ai`` package is importable."""
    return importlib.util.find_spec("crawl4ai") is not None


def is_crawl_allowed(url: str, extra_hosts: tuple[str, ...] = ()) -> bool:
    """Only public http(s) pages on campus hosts; ERP host only for public curriculum-style paths."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if not (host.endswith(ALLOWED_HOST_SUFFIXES) or host in extra_hosts):
        return False
    if host.startswith("erp.") and not _ERP_PUBLIC_PATH.search(parsed.path):
        return False
    return True


async def default_http_fetcher(url: str) -> str:
    """Plain HTTP GET returning HTML text (PDFs are converted to text via pdfplumber)."""
    async with httpx.AsyncClient(follow_redirects=True, timeout=20.0,
                                 headers={"User-Agent": "KGP-Campus-MCP/0.2 (educational)"}) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        if url.lower().endswith(".pdf") or "pdf" in resp.headers.get("content-type", "").lower():
            import pdfplumber

            with pdfplumber.open(io.BytesIO(resp.content)) as pdf:
                return "\n".join((p.extract_text() or "") for p in pdf.pages)
        return resp.text


class Crawl4AIAdapter(SourceAdapter):
    """Public-page crawler returning normalized CampusEntity objects."""

    DEFAULT_TTL = 3600

    def __init__(
        self,
        seed_url: str,
        query: str = "",
        model: type[BaseModel] = EventEntity,
        mode: CrawlMode = "extraction",
        max_pages: int = 5,
        http_fetcher: HttpFetcher | None = None,
        use_crawl4ai: bool | None = None,
        llm_provider: str = "gemini/gemini-2.5-flash",
        schema_cache_path: Path | None = None,
        use_llm_fallback: bool = False,
        delay_seconds: float = 0.5,
        extra_allowed_hosts: tuple[str, ...] = (),
    ):
        self.seed_url = seed_url
        self.query = query
        self.model = model
        self.mode = mode
        self.max_pages = max(1, min(max_pages, 20))
        self.http_fetcher = http_fetcher or default_http_fetcher
        self.use_crawl4ai = crawl4ai_available() if use_crawl4ai is None else (use_crawl4ai and crawl4ai_available())
        self.llm_provider = llm_provider
        self.schema_cache_path = schema_cache_path
        self.use_llm_fallback = use_llm_fallback
        self.delay_seconds = delay_seconds
        self.extra_allowed_hosts = extra_allowed_hosts

    # ------------------------------------------------------------------ fetch
    async def fetch(self, query: str = "", **kwargs: Any) -> list[dict[str, Any]]:
        if not is_crawl_allowed(self.seed_url, self.extra_allowed_hosts):
            raise ValueError(f"URL not allowed for crawling (public campus pages only): {self.seed_url}")
        prev_query = self.query
        if query:
            self.query = query
        try:
            pages = await self.discover() if self.mode == "discovery" else await self._fetch_pages([self.seed_url])
        finally:
            self.query = prev_query
        self.last_source_type = "live" if self.http_fetcher is default_http_fetcher else "fixture"
        self.last_fetch = datetime.now(timezone.utc).isoformat()
        return pages

    async def discover(self) -> list[dict[str, Any]]:
        """Find the pages most relevant to ``self.query`` starting from ``self.seed_url``."""
        if self.use_crawl4ai:
            try:
                pages = await self._discover_with_crawl4ai()
                if pages:
                    return pages
            except Exception as exc:  # optional dependency / browser may be missing
                logger.warning(f"Crawl4AI discovery failed ({exc}); using HTTP fallback.")
        return await self._discover_fallback()

    async def _discover_with_crawl4ai(self) -> list[dict[str, Any]]:
        from crawl4ai import AdaptiveConfig, AdaptiveCrawler, AsyncWebCrawler

        async with AsyncWebCrawler() as crawler:
            adaptive = AdaptiveCrawler(crawler, AdaptiveConfig(max_pages=self.max_pages))
            await adaptive.digest(start_url=self.seed_url, query=self.query)
            docs = adaptive.get_relevant_content(top_k=self.max_pages)
        return [
            {"url": d.get("url", self.seed_url), "markdown": d.get("content", "")}
            for d in docs
            if is_crawl_allowed(str(d.get("url", "")), self.extra_allowed_hosts)
        ]

    async def _discover_fallback(self) -> list[dict[str, Any]]:
        seed_html = await self.http_fetcher(self.seed_url)
        ranked = self.rank_links(seed_html, self.seed_url, self.query)
        urls = [self.seed_url] + [u for u in ranked if u != self.seed_url][: self.max_pages - 1]
        pages = [{"url": self.seed_url, "html": seed_html}]
        pages += await self._fetch_pages(urls[1:])
        return pages

    def rank_links(self, html: str, base_url: str, query: str) -> list[str]:
        """Score same-site links by overlap between the query terms and anchor text / path."""
        terms = {t for t in re.findall(r"[a-z0-9]+", query.lower()) if len(t) > 2}
        soup = BeautifulSoup(html, "html.parser")
        scored: dict[str, int] = {}
        for a in soup.find_all("a", href=True):
            url = urljoin(base_url, str(a["href"])).split("#")[0]
            if not is_crawl_allowed(url, self.extra_allowed_hosts):
                continue
            haystack = f"{a.get_text(' ', strip=True)} {urlparse(url).path}".lower()
            score = sum(1 for t in terms if t in haystack)
            if score:
                scored[url] = max(scored.get(url, 0), score)
        return [u for u, _ in sorted(scored.items(), key=lambda kv: (-kv[1], kv[0]))]

    async def _fetch_pages(self, urls: list[str]) -> list[dict[str, Any]]:
        pages: list[dict[str, Any]] = []
        for idx, url in enumerate(urls[: self.max_pages]):
            if not is_crawl_allowed(url, self.extra_allowed_hosts):
                logger.warning(f"Skipping disallowed URL: {url}")
                continue
            if idx and self.delay_seconds:
                await asyncio.sleep(self.delay_seconds)  # be polite to campus servers
            if self.use_crawl4ai:
                try:
                    items = await self._extract_with_crawl4ai(url)
                    if items:
                        pages.append({"url": url, "items": items})
                        continue
                except Exception as exc:
                    logger.warning(f"Crawl4AI extraction failed for {url} ({exc}); using HTTP fallback.")
            try:
                pages.append({"url": url, "html": await self.http_fetcher(url)})
            except Exception as exc:
                logger.warning(f"Fetch failed for {url}: {exc}")
        return pages

    async def _extract_with_crawl4ai(self, url: str) -> list[dict[str, Any]]:
        """LLMExtractionStrategy (schema-driven), or a cached CSS schema when available."""
        from crawl4ai import AsyncWebCrawler, CacheMode, CrawlerRunConfig

        if self.schema_cache_path and self.schema_cache_path.exists():
            from crawl4ai.extraction_strategy import JsonCssExtractionStrategy

            strategy: Any = JsonCssExtractionStrategy(json.loads(self.schema_cache_path.read_text(encoding="utf-8")))
        else:
            from crawl4ai import LLMConfig
            from crawl4ai.extraction_strategy import LLMExtractionStrategy

            strategy = LLMExtractionStrategy(
                llm_config=LLMConfig(provider=self.llm_provider, api_token=os.getenv("GEMINI_API_KEY")),
                schema=self.model.model_json_schema(),
                extraction_type="schema",
                instruction=(
                    f"Extract every {self.model.__name__} item relevant to: {self.query or 'campus information'}. "
                    "Dates must be ISO YYYY-MM-DD and times 24-hour HH:MM. Use null when not stated. Do not invent data."
                ),
            )
        async with AsyncWebCrawler() as crawler:
            result = await crawler.arun(url, config=CrawlerRunConfig(extraction_strategy=strategy, cache_mode=CacheMode.BYPASS))
        data = json.loads(result.extracted_content or "[]")
        return [d for d in data if isinstance(d, dict)]

    # ------------------------------------------------------------------ parse
    async def parse(self, raw: list[dict[str, Any]]) -> list[CampusEntity]:
        entities: dict[str, CampusEntity] = {}
        for page in raw:
            url = str(page.get("url") or self.seed_url)
            if page.get("items"):
                items = page["items"]
                confidence = 0.8
            elif page.get("html") is not None:
                items = await self._items_from_html(str(page["html"]), url)
                confidence = 0.6
            else:
                items = self.heuristic_extract_markdown(str(page.get("markdown") or ""), url)
                confidence = 0.6
            for item in items:
                try:
                    parsed = self.model(**{**item, "url": item.get("url") or url, "confidence": item.get("confidence", confidence)})
                except ValidationError as exc:
                    logger.debug(f"Dropping invalid extracted item {item}: {exc}")
                    continue
                entity = self.to_campus_entity(parsed)
                if entity:
                    entities[entity.id] = entity
        return list(entities.values())

    async def _items_from_html(self, html: str, url: str) -> list[dict[str, Any]]:
        items = self.heuristic_extract_html(html, url)
        if not items and self.use_llm_fallback:
            items = await self._llm_fallback(html)
        return items

    async def _llm_fallback(self, html: str) -> list[dict[str, Any]]:
        from kgp_mcp.infrastructure.llm_extractor import LLMExtractor

        extractor = LLMExtractor()
        if not extractor.client:
            return []
        text = re.sub(r"\s+", " ", BeautifulSoup(html, "html.parser").get_text(" ", strip=True))
        return await extractor.extract(
            raw_text=text,
            schema_description=f"Extract {self.model.__name__} items: {json.dumps(self.model.model_json_schema().get('properties', {}))}",
            example_json=json.dumps({k: None for k in self.model.model_fields}),
        )

    # ------------------------------------------------- heuristic (no-LLM) extraction
    def heuristic_extract_html(self, html: str, url: str) -> list[dict[str, Any]]:
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup.find_all(["script", "style", "nav", "footer", "header"]):
            tag.decompose()
        blocks = soup.find_all("article") or [
            el for el in soup.find_all(["li", "div", "tr"])
            if _BLOCK_CLASS.search(" ".join(el.get_attribute_list("class"))) and not el.find(["article"])
        ] or soup.find_all("li")
        items: list[dict[str, Any]] = []
        for block in blocks:
            text = re.sub(r"\s+", " ", block.get_text(" ", strip=True))
            if len(text) < 8:
                continue
            heading = block.find(["h1", "h2", "h3", "h4", "strong", "b", "a"])
            title = (heading.get_text(" ", strip=True) if heading else text[:100]).strip()
            link = block.find("a", href=True)
            href = urljoin(url, str(link["href"])) if link else url
            item = self._text_to_item(title, text, href)
            if item:
                items.append(item)
        return items

    def heuristic_extract_markdown(self, markdown: str, url: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for line in markdown.splitlines():
            line = line.strip(" -*#\t")
            if len(line) < 8:
                continue
            item = self._text_to_item(re.sub(r"[\[\]]|\(http\S+\)", "", line)[:120], line, url)
            if item:
                items.append(item)
        return items

    def _text_to_item(self, title: str, text: str, url: str) -> dict[str, Any] | None:
        if self.model is CourseEntity:
            m = _COURSE_CODE.search(text)
            if not m:
                return None
            rest = text.replace(m.group(1), "").strip(" -:|")
            return {"course_code": m.group(1), "title": (rest or title)[:200], "url": url}
        date_iso, time_24 = normalize_date(text), normalize_time(text)
        if self.model is NoticeEntity:
            return {"title": title[:200], "summary": text[:400], "published_date": date_iso,
                    "subtype": classify_event_subtype(title, text), "url": url}
        venue_match = _VENUE.search(text)
        venue = (venue_match.group(1) or venue_match.group(2)).strip() if venue_match else None
        return {"title": title[:200], "description": text[:500], "event_date": date_iso, "event_time": time_24,
                "venue": venue, "subtype": classify_event_subtype(title, text), "url": url}

    # ------------------------------------------------------------- entity mapping
    def to_campus_entity(self, parsed: Any) -> CampusEntity | None:
        if isinstance(parsed, EventEntity):
            subtype = parsed.subtype or classify_event_subtype(parsed.title, parsed.description)
            confirmed = bool(parsed.event_date and parsed.event_time)
            return CampusEntity(
                id=self._make_id("event", parsed.url, parsed.title), entity_type="event",
                title=parsed.title[:200], description=parsed.description,
                source_url=parsed.url or self.seed_url, source_priority=40, confidence=parsed.confidence,
                timing_confirmed=confirmed,
                metadata={"subtype": subtype, "society": parsed.society, "event_date": parsed.event_date or "",
                          "event_time": parsed.event_time, "venue": parsed.venue, "extractor": self._extractor_name()},
            )
        if isinstance(parsed, NoticeEntity):
            subtype = parsed.subtype or classify_event_subtype(parsed.title, parsed.summary)
            return CampusEntity(
                id=self._make_id("notice", parsed.url, parsed.title), entity_type="notice",
                title=parsed.title[:200], description=parsed.summary,
                source_url=parsed.url or self.seed_url, source_priority=40, confidence=parsed.confidence,
                timing_confirmed=bool(parsed.published_date),
                metadata={"subtype": subtype, "published_date": parsed.published_date, "extractor": self._extractor_name()},
            )
        if isinstance(parsed, CourseEntity):
            return CampusEntity(
                id=f"course:{parsed.course_code.lower()}", entity_type="course", title=parsed.title[:200],
                description=f"[{parsed.department or parsed.course_code[:2]}] {parsed.course_code} - {parsed.title}",
                source_url=parsed.url or self.seed_url, source_priority=60, confidence=parsed.confidence,
                metadata={"course_code": parsed.course_code, "department": parsed.department, "credits": parsed.credits,
                          "ltp": parsed.ltp, "professors": parsed.professor, "semester": parsed.semester},
            )
        return None

    def _extractor_name(self) -> str:
        return "crawl4ai" if self.use_crawl4ai else "heuristic"

    @staticmethod
    def _make_id(prefix: str, url: str | None, title: str) -> str:
        digest = hashlib.sha1(f"{url}|{title}".encode()).hexdigest()[:10]
        return f"{prefix}:crawl:{digest}"
