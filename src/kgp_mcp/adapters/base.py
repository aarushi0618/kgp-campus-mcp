"""Abstract SourceAdapter interface — all data source integrations implement this."""
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from kgp_mcp.models.campus_entity import CampusEntity

# Load project .env once (non-overriding) so standalone adapter usage picks up live API URLs
_ROOT_DIR = Path(__file__).resolve().parent.parent.parent.parent
load_dotenv(_ROOT_DIR / ".env", override=False)


class SourceAdapter(ABC):
    """Base class for all campus data source adapters.

    Every adapter must implement fetch(), parse(), and to_campus_entity().
    Domain services depend ONLY on this interface, never on concrete implementations.
    """

    last_source_type: str = "uninitialized"
    last_fetch: str | None = None
    last_error: str | None = None

    @abstractmethod
    async def fetch(self, query: str = "", **kwargs: Any) -> Any:
        """Fetch raw data from the external source or local fallback.

        Args:
            query: Optional search query or filter string (empty string fetches full dataset).
            **kwargs: Adapter-specific optional fetch parameters.

        Returns:
            Raw data (HTML string, PDF bytes, JSON dict/list, etc.)
        """
        ...

    @abstractmethod
    async def parse(self, raw: Any) -> list[CampusEntity]:
        """Parse raw data into normalized CampusEntity objects.

        Args:
            raw: The output of fetch().

        Returns:
            List of normalized CampusEntity objects.
        """
        ...

    @abstractmethod
    def to_campus_entity(self, parsed: Any) -> CampusEntity | None:
        """Convert a single parsed item into a CampusEntity.

        Args:
            parsed: A single item from the parse() output.

        Returns:
            A normalized CampusEntity, or None if the item should be skipped.
        """
        ...

    async def get_entities(self, query: str = "", **kwargs: Any) -> list[CampusEntity]:
        """Convenience method: fetch, parse, and return entities."""
        raw = await self.fetch(query=query, **kwargs)
        return await self.parse(raw)
