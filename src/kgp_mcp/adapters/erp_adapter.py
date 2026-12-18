"""ERP Adapter: Reads locally synced department timetables."""
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from kgp_mcp.adapters.base import SourceAdapter
from kgp_mcp.models.campus_entity import CampusEntity

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parent.parent.parent.parent
DATA_FILE = str(ROOT_DIR / "data" / "erp_timetable_data.json")


class ERPAdapter(SourceAdapter):
    """Reads the JSON cache created by scripts/erp_full_sync.py."""
    DEFAULT_TTL = 86400

    async def fetch(self, query: str = "", **kwargs: Any) -> dict:
        self.last_error = None
        data_path = Path(DATA_FILE)
        if not data_path.exists():
            logger.warning(f"ERP data file not found: {DATA_FILE}")
            self.last_source_type = "fixture"
            self.last_fetch = datetime.now(timezone.utc).isoformat()
            return {"department_timetables": []}

        try:
            with open(data_path, encoding="utf-8") as f:
                data = json.load(f)
            self.last_source_type = "fixture"
            self.last_fetch = datetime.now(timezone.utc).isoformat()
            q = (query or "").strip().lower()
            if q:
                filtered = [
                    it for it in data.get("department_timetables", [])
                    if q in str(it.get("subject_code") or "").lower()
                    or q in str(it.get("subject_name") or "").lower()
                    or q in str(it.get("department") or "").lower()
                ]
                return {"department_timetables": filtered}
            return data
        except Exception as e:
            self.last_error = str(e)
            logger.error(f"Failed to read ERP data file {DATA_FILE}: {e}")
            return {"department_timetables": []}

    async def parse(self, raw: dict) -> list[CampusEntity]:
        entities = []
        for item in raw.get("department_timetables", []):
            try:
                entities.append(self.to_campus_entity(item))
            except Exception as e:
                logger.warning(f"Skipping malformed ERP timetable item: {e}")
        return entities

    def to_campus_entity(self, parsed: dict) -> CampusEntity:
        # Use .get() to prevent KeyError crashes
        subject = (parsed.get("subject_code") or "Unknown").strip()
        subject_name = (parsed.get("subject_name") or "").strip()
        profs = (parsed.get("professors") or "Not specified").strip()
        room = (parsed.get("room") or "Not specified").strip()
        slot = (parsed.get("slot") or "Not specified").strip()
        credits = str(parsed.get("credits") or "").strip()
        dept = (parsed.get("department") or subject[:2] or "Unknown").strip()

        title = f"{subject}: {subject_name} ({dept})" if subject_name else f"{subject} ({dept})"
        desc_parts = [
            f"Subject: {subject_name}" if subject_name else None,
            f"Slot: {slot}",
            f"Room: {room}",
            f"Profs: {profs}",
            f"Credits: {credits}" if credits else None,
        ]
        description = " | ".join(p for p in desc_parts if p)

        return CampusEntity(
            id=f"timetable:{dept}:{subject}",
            entity_type="course",
            title=title[:200],
            description=description,
            source_url="https://erp.iitkgp.ac.in/",
            metadata={
                "department": dept,
                "subject_code": subject,
                "subject_name": subject_name,
                "professors": profs,
                "slot": slot,
                "credits": credits,
                "room": room,
                "raw_text": parsed.get("raw_text", ""),
            },
        )
