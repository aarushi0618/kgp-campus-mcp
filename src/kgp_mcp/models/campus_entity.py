"""Core CampusEntity schema — all domain services normalize to this shape."""
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

EntityType = Literal[
    "course",
    "event",
    "location",
    "hall",
    "notice",
    "calendar_entry",
    "faculty",
    "grade_distribution",
    "wiki",
    "pyq",
]


class TimetableSlot(BaseModel):
    """A single timetable slot within a course."""
    day: Literal["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
    start_time: str = Field(..., description="HH:MM 24-hour format, e.g. 10:00")
    end_time: str = Field(..., description="HH:MM 24-hour format, e.g. 10:55")
    room: str | None = None


class CampusEntity(BaseModel):
    """Normalized campus entity — the common shape all adapters return."""
    id: str = Field(..., description="Globally unique ID, e.g. 'course:cs60050'")
    entity_type: EntityType = Field(..., description="Discriminator for entity subtype")
    title: str = Field(..., description="Human-readable title")
    description: str | None = Field(None, description="Free-text description")
    source_url: str = Field(..., description="Origin URL scraped/parsed from")
    last_updated: datetime = Field(
        default_factory=datetime.now,
        description="ISO 8601 timestamp of last fetch",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Entity-type-specific extension fields",
    )

    # ---- Provenance ----
    source_priority: int = Field(
        default=50,
        ge=0,
        le=100,
        description="Trust ranking of the source (higher = more authoritative)",
    )
    confidence: float = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        description="Extraction confidence (1.0 for structured APIs, lower for LLM/heuristic extraction)",
    )
    timing_confirmed: bool = Field(
        default=True,
        description="False when an event/notice lacks a confirmed date and time",
    )
    is_stale: bool = Field(
        default=False,
        description="True when the data is known to be older than its source TTL",
    )
