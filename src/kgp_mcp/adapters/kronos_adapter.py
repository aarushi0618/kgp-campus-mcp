"""Kronos / KGP Grades adapter: grade-distribution data from local JSON/CSV exports.

Public sources (MetaKGP Kronos, KGP Grades datasets) can be pulled and normalized into
``data/kronos_grades.json`` with ``Scripts/load_kronos.py``. This adapter only reads
local files, so it works fully offline and is easy to test with fixtures in ``samples/``.
"""
import csv
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from kgp_mcp.adapters.base import SourceAdapter
from kgp_mcp.infrastructure.database import ROOT_DIR
from kgp_mcp.models.campus_entity import CampusEntity

logger = logging.getLogger(__name__)

GRADE_KEYS = ("EX", "A", "B", "C", "D", "P", "F")
DEFAULT_DATA_PATH = ROOT_DIR / "data" / "kronos_grades.json"
SAMPLE_DATA_PATH = ROOT_DIR / "samples" / "kronos_grades.json"
DEFAULT_DATA_SOURCE = "MetaKGP Kronos / KGP Grades (historical, self-reported)"


def normalize_record(rec: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize one raw record (JSON object or CSV row) into the canonical grade schema."""
    code = str(rec.get("course_code") or rec.get("code") or "").strip().upper()
    if not code:
        return None
    grades: dict[str, int] = {}
    for key in GRADE_KEYS:
        raw = rec.get(key, rec.get(key.lower(), rec.get("grades", {}).get(key) if isinstance(rec.get("grades"), dict) else 0))
        try:
            grades[key] = int(float(raw or 0))
        except (TypeError, ValueError):
            grades[key] = 0
    return {
        "course_code": code,
        "title": str(rec.get("title") or rec.get("course_name") or "").strip(),
        "professor": str(rec.get("professor") or rec.get("instructor") or "").strip(),
        "semester": str(rec.get("semester") or rec.get("term") or "").strip(),
        "grades": grades,
        "data_source": str(rec.get("data_source") or DEFAULT_DATA_SOURCE),
        "last_updated": str(rec.get("last_updated") or ""),
    }


def load_records(path: Path) -> list[dict[str, Any]]:
    """Load raw records from a .json or .csv export."""
    if not path.exists():
        return []
    if path.suffix.lower() == ".csv":
        with open(path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("records") or data.get("courses") or []
    return [d for d in data if isinstance(d, dict)]


class KronosAdapter(SourceAdapter):
    """Reads grade distributions and exposes them as ``grade_distribution`` CampusEntity objects."""

    DEFAULT_TTL = 604800

    def __init__(self, data_path: Path | None = None):
        if data_path is not None:
            self.data_path = data_path
        else:
            self.data_path = DEFAULT_DATA_PATH if DEFAULT_DATA_PATH.exists() else SAMPLE_DATA_PATH

    async def fetch(self, query: str = "", **kwargs: Any) -> list[dict[str, Any]]:
        records = load_records(self.data_path)
        self.last_source_type = "fixture"
        self.last_fetch = datetime.now(timezone.utc).isoformat()
        self.last_error = None
        q = (query or "").strip().lower()
        if q:
            records = [
                r for r in records
                if q in str(r.get("course_code") or r.get("code") or "").lower()
                or q in str(r.get("title") or r.get("course_name") or "").lower()
                or q in str(r.get("professor") or r.get("instructor") or "").lower()
            ]
        return records

    async def parse(self, raw: list[dict[str, Any]]) -> list[CampusEntity]:
        entities = []
        for rec in raw:
            normalized = normalize_record(rec)
            if normalized:
                entity = self.to_campus_entity(normalized)
                if entity:
                    entities.append(entity)
        return entities

    def to_campus_entity(self, parsed: dict[str, Any]) -> CampusEntity | None:
        total = sum(parsed["grades"].values())
        dist = ", ".join(f"{k}:{v}" for k, v in parsed["grades"].items())
        sem = parsed.get("semester") or "n/a"
        prof = parsed.get("professor") or "unknown"
        slug = "_".join(x for x in (parsed["course_code"].lower(), prof.lower().replace(" ", "_"), sem.lower().replace(" ", "_")) if x)
        return CampusEntity(
            id=f"grades:{slug}",
            entity_type="grade_distribution",
            title=f"{parsed['course_code']} grade distribution" + (f" ({sem})" if sem != "n/a" else ""),
            description=f"{dist} (n={total}); professor then: {prof}",
            source_url=self.data_path.name,
            source_priority=30,
            confidence=0.6,
            metadata={**parsed, "total_students": total},
        )
