"""IQPS (Intelligent Question Paper Search) Adapter for MetaKGP PYQs.

Supports live IQPS API (https://qp.metakgp.org/api/search) when configured via
IQPS_API_URL or use_live=True, with automatic fallback to local/sample JSON fixtures.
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

DEFAULT_IQPS_API_URL = "https://qp.metakgp.org/api/search"
DEFAULT_DATA_PATH = ROOT_DIR / "data" / "iqps_pyqs.json"
SAMPLE_DATA_PATH = ROOT_DIR / "samples" / "iqps_pyqs.json"

IQPSFetcher = Callable[[str, dict[str, Any]], Awaitable[Any]]

_EXAM_ALIASES = {
    "midsem": "midsem",
    "mid": "midsem",
    "mid-sem": "midsem",
    "mid semester": "midsem",
    "endsem": "endsem",
    "end": "endsem",
    "end-sem": "endsem",
    "end semester": "endsem",
    "ct": "class_test",
    "class test": "class_test",
    "class_test": "class_test",
    "quiz": "class_test",
}


def normalize_exam_type(raw: str | None) -> str | None:
    if not raw:
        return None
    key = raw.strip().lower()
    return _EXAM_ALIASES.get(key, key)


async def _default_iqps_fetcher(url: str, params: dict[str, Any]) -> Any:
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        resp = await client.get(url, params=params, headers={"User-Agent": "KGP-Campus-MCP/0.2"})
        resp.raise_for_status()
        return parse_json_response(resp, "IQPS")


class IQPSAdapter(SourceAdapter):
    """Adapter for MetaKGP IQPS previous-year question papers."""

    DEFAULT_TTL = 86400

    def __init__(
        self,
        api_url: str | None = None,
        data_path: Path | None = None,
        http_fetcher: IQPSFetcher | None = None,
        use_live: bool | None = None,
    ):
        env_url = os.getenv("IQPS_API_URL", "").strip()
        self.api_url = api_url or env_url or DEFAULT_IQPS_API_URL
        self.data_path = data_path or (DEFAULT_DATA_PATH if DEFAULT_DATA_PATH.exists() else SAMPLE_DATA_PATH)
        self.http_fetcher = http_fetcher or _default_iqps_fetcher
        self.use_live = use_live if use_live is not None else bool(env_url or http_fetcher is not None)
        self.last_source_type: str = "uninitialized"
        self.last_fetch: str | None = None
        self.last_error: str | None = None

    def _load_fixture(self) -> list[dict[str, Any]]:
        if not self.data_path.exists():
            return []
        raw = json.loads(self.data_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw = raw.get("papers") or raw.get("results") or []
        return [r for r in raw if isinstance(r, dict)]

    async def fetch(
        self,
        query: str = "",
        course_code: str | None = None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        """Fetch PYQ metadata from IQPS API (if enabled) or local fixture."""
        self.last_error = None
        target = (course_code or query or "").strip()
        if self.use_live:
            try:
                params: dict[str, Any] = {}
                if target:
                    params["course"] = target.upper()
                payload = await self.http_fetcher(self.api_url, params)
                items = payload if isinstance(payload, list) else (payload.get("papers") or payload.get("results") or [])
                if items:
                    self.last_source_type = "live"
                    self.last_fetch = datetime.now(timezone.utc).isoformat()
                    return [r for r in items if isinstance(r, dict)]
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning(f"[IQPS] Live API failed ({exc}); falling back to local fixture.")

        records = self._load_fixture()
        if target:
            tl = target.lower()
            records = [
                r for r in records
                if tl in str(r.get("course_code") or r.get("code") or "").lower()
                or tl in str(r.get("course_name") or r.get("title") or "").lower()
                or tl in str(r.get("department") or "").lower()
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
        course_name = str(parsed.get("course_name") or parsed.get("title") or "").strip()
        if not code and not course_name:
            return None
        exam_type = normalize_exam_type(str(parsed.get("exam_type") or parsed.get("exam") or "endsem")) or "endsem"
        raw_year = parsed.get("year")
        try:
            year = int(raw_year) if raw_year is not None and str(raw_year).strip() else None
        except (TypeError, ValueError):
            year = None
        semester = str(parsed.get("semester") or "").strip()
        department = str(parsed.get("department") or (code[:2] if len(code) >= 2 else "")).strip().upper()
        paper_url = str(
            parsed.get("paper_url")
            or parsed.get("file_link")
            or parsed.get("url")
            or f"https://qp.metakgp.org/?query={code}"
        ).strip()

        slug_parts = [code.lower() or "paper", exam_type, str(year or "na"), semester.lower() or "na"]
        slug = re.sub(r"[^a-z0-9_]+", "_", "_".join(slug_parts)).strip("_")
        label = exam_type.replace("_", " ").title()
        title = f"{code} {label} ({year or 'n/a'})" + (f" — {course_name}" if course_name else "")
        desc = f"{course_name or code} | Exam: {label} | Year: {year or 'n/a'} {semester} | Link: {paper_url}".strip()

        return CampusEntity(
            id=f"pyq:{slug}",
            entity_type="pyq",
            title=title[:200],
            description=desc[:1000],
            source_url=paper_url,
            source_priority=75 if self.last_source_type == "live" else 60,
            confidence=0.95 if self.last_source_type == "live" else 0.85,
            metadata={
                "course_code": code,
                "course_name": course_name,
                "department": department,
                "exam_type": exam_type,
                "year": year,
                "semester": semester,
                "paper_url": paper_url,
                "source_type": self.last_source_type,
            },
        )
