"""Structured extraction schemas used by the Crawl4AI adapter (LLM / CSS-schema extraction targets)."""

from pydantic import BaseModel, Field


class _ExtractedBase(BaseModel):
    url: str | None = Field(None, description="Page or item URL the data was extracted from")
    confidence: float = Field(0.6, ge=0.0, le=1.0, description="Extraction confidence")


class EventEntity(_ExtractedBase):
    """A campus event (talk, fest, competition, election, ...)."""
    title: str = Field(..., description="Event title")
    description: str | None = Field(None, description="Short description")
    society: str | None = Field(None, description="Organising society/club/hall")
    event_date: str | None = Field(None, description="ISO date YYYY-MM-DD if stated, else null")
    event_time: str | None = Field(None, description="24-hour HH:MM if stated, else null")
    venue: str | None = Field(None, description="Venue if stated")
    subtype: str | None = Field(None, description="election|cultural|technical|sports|notice")


class NoticeEntity(_ExtractedBase):
    """A notice, circular or result announcement."""
    title: str = Field(..., description="Notice title")
    summary: str | None = Field(None, description="One or two sentence summary")
    published_date: str | None = Field(None, description="ISO date YYYY-MM-DD if stated")
    subtype: str | None = Field(None, description="election|cultural|technical|sports|notice")


class CourseEntity(_ExtractedBase):
    """A course listing from a public curriculum page."""
    course_code: str = Field(..., description="Course code such as CS21003")
    title: str = Field(..., description="Course title")
    department: str | None = None
    credits: str | None = None
    ltp: str | None = Field(None, description="Lecture-Tutorial-Practical, e.g. 3-1-0")
    professor: str | None = None
    semester: str | None = None
