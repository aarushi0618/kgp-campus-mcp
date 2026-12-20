"""ChillZone Empty Classrooms Adapter.

Computes available empty classrooms for a given day, 24-hour time, and building/complex
(Nalanda, Vikramshila, Main Building, etc.) using live ChillZone data (CHILLZONE_API_URL)
or cached local/sample timetable slot fixtures.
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
from kgp_mcp.infrastructure.database import ROOT_DIR, normalize_time_24h, parse_time_to_minutes
from kgp_mcp.models.campus_entity import CampusEntity

logger = logging.getLogger(__name__)

DEFAULT_CHILLZONE_API_URL = "https://chillzone.metakgp.org/api/rooms"
DEFAULT_DATA_PATH = ROOT_DIR / "data" / "chillzone_rooms.json"
SAMPLE_DATA_PATH = ROOT_DIR / "samples" / "chillzone_rooms.json"

RoomFetcher = Callable[[str], Awaitable[Any]]

_DAY_ALIASES = {
    "mon": "Monday", "monday": "Monday",
    "tue": "Tuesday", "tues": "Tuesday", "tuesday": "Tuesday",
    "wed": "Wednesday", "wednesday": "Wednesday",
    "thu": "Thursday", "thur": "Thursday", "thurs": "Thursday", "thursday": "Thursday",
    "fri": "Friday", "friday": "Friday",
    "sat": "Saturday", "saturday": "Saturday",
    "sun": "Sunday", "sunday": "Sunday",
}


def normalize_day(day: str | None) -> str:
    if not day or not day.strip():
        return datetime.now().strftime("%A")
    key = day.strip().lower()
    return _DAY_ALIASES.get(key, day.strip().capitalize())


async def _default_room_fetcher(url: str) -> Any:
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        resp = await client.get(url, headers={"User-Agent": "KGP-Campus-MCP/0.2"})
        resp.raise_for_status()
        return parse_json_response(resp, "ChillZone")


class ChillZoneAdapter(SourceAdapter):
    """Adapter for finding empty classrooms across IIT KGP academic complexes."""

    DEFAULT_TTL = 3600

    def __init__(
        self,
        api_url: str | None = None,
        data_path: Path | None = None,
        http_fetcher: RoomFetcher | None = None,
        use_live: bool | None = None,
    ):
        env_url = os.getenv("CHILLZONE_API_URL", "").strip()
        self.api_url = api_url or env_url or DEFAULT_CHILLZONE_API_URL
        self.data_path = data_path or (DEFAULT_DATA_PATH if DEFAULT_DATA_PATH.exists() else SAMPLE_DATA_PATH)
        self.http_fetcher = http_fetcher or _default_room_fetcher
        self.use_live = use_live if use_live is not None else bool(env_url or http_fetcher is not None)
        self.last_source_type: str = "uninitialized"
        self.last_fetch: str | None = None
        self.last_error: str | None = None

    def _load_fixture(self) -> list[dict[str, Any]]:
        if not self.data_path.exists():
            return []
        raw = json.loads(self.data_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw = raw.get("rooms") or []
        return [r for r in raw if isinstance(r, dict)]

    async def fetch(self, query: str = "", **kwargs: Any) -> list[dict[str, Any]]:
        self.last_error = None
        q = (query or "").strip().lower()
        if self.use_live:
            try:
                payload = await self.http_fetcher(self.api_url)
                items = payload if isinstance(payload, list) else (payload.get("rooms") or [])
                if items:
                    self.last_source_type = "live"
                    self.last_fetch = datetime.now(timezone.utc).isoformat()
                    live_records = [r for r in items if isinstance(r, dict)]
                    if q:
                        live_records = [
                            r for r in live_records
                            if q in str(r.get("room") or r.get("name") or "").lower()
                            or q in str(r.get("building") or r.get("complex") or "").lower()
                        ]
                    return live_records
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning(f"[ChillZone] Live API failed ({exc}); falling back to local fixture.")

        records = self._load_fixture()
        if q:
            records = [
                r for r in records
                if q in str(r.get("room") or r.get("name") or "").lower()
                or q in str(r.get("building") or r.get("complex") or "").lower()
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
        room = str(parsed.get("room") or parsed.get("name") or "").strip().upper()
        if not room:
            return None
        building = str(parsed.get("building") or parsed.get("complex") or "Campus").strip()
        capacity = parsed.get("capacity")
        slots = parsed.get("occupied_slots") or []
        norm_slots = [
            {
                "day": normalize_day(s.get("day")),
                "start": normalize_time_24h(s.get("start")),
                "end": normalize_time_24h(s.get("end")),
                "course_code": str(s.get("course_code") or "").strip().upper(),
            }
            for s in slots
            if isinstance(s, dict)
        ]
        safe_id = re.sub(r"[^a-z0-9]+", "_", room.lower()).strip("_")
        cap_str = f" | Capacity: {capacity}" if capacity else ""
        return CampusEntity(
            id=f"room:{safe_id}",
            entity_type="location",
            title=f"{room} ({building})",
            description=f"Classroom {room} in {building}{cap_str} | Tracked slots: {len(norm_slots)}",
            source_url="https://chillzone.metakgp.org/" if self.last_source_type == "live" else f"local:{self.data_path.name}",
            source_priority=70 if self.last_source_type == "live" else 55,
            confidence=0.9 if self.last_source_type == "live" else 0.8,
            metadata={
                "room": room,
                "building": building,
                "facility_type": "classroom",
                "capacity": capacity,
                "occupied_slots": norm_slots,
                "source_type": self.last_source_type,
            },
        )

    async def find_empty_rooms(
        self,
        day: str | None = None,
        time: str | None = None,
        building: str | None = None,
    ) -> list[CampusEntity]:
        """Deterministically return classrooms free at (day, time), optionally filtered by building."""
        target_day = normalize_day(day)
        now = datetime.now()
        target_mins = parse_time_to_minutes(time) if time else (now.hour * 60 + now.minute)
        if target_mins is None:
            raise ValueError(f"Unparseable time '{time}'; use 24-hour 'HH:MM' or 'HH:MM AM/PM'.")
        target_hhmm = f"{target_mins // 60:02d}:{target_mins % 60:02d}"

        all_rooms = await self.get_entities()
        b_filter = (building or "").strip().lower()
        free_rooms: list[CampusEntity] = []

        for entity in all_rooms:
            b_name = str(entity.metadata.get("building") or "").lower()
            room_code = str(entity.metadata.get("room") or "").lower()
            if b_filter and b_filter not in b_name and b_filter not in room_code:
                continue

            occupied = False
            next_start: int | None = None
            for slot in entity.metadata.get("occupied_slots", []):
                if slot.get("day") != target_day:
                    continue
                s_min = parse_time_to_minutes(slot.get("start"))
                e_min = parse_time_to_minutes(slot.get("end"))
                if s_min is None or e_min is None:
                    continue
                if s_min <= target_mins < e_min:
                    occupied = True
                    break
                if s_min > target_mins and (next_start is None or s_min < next_start):
                    next_start = s_min

            if occupied:
                continue

            free_until = f"{next_start // 60:02d}:{next_start % 60:02d}" if next_start is not None else "End of day"
            enriched_meta = {
                **entity.metadata,
                "is_empty": True,
                "checked_day": target_day,
                "checked_time": target_hhmm,
                "free_until": free_until,
            }
            free_rooms.append(
                entity.model_copy(
                    update={
                        "description": (
                            f"Available on {target_day} at {target_hhmm} (free until {free_until}) | "
                            f"{entity.metadata.get('building')}"
                        ),
                        "metadata": enriched_meta,
                    }
                )
            )

        return free_rooms
