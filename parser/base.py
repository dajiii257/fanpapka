"""
Abstract base class for marketplace adapters.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from src.models.product import MarketplaceSource, RawProduct


class MarketplaceAdapter(ABC):
    """Interface that every marketplace adapter must implement."""

    @property
    @abstractmethod
    def source(self) -> MarketplaceSource:
        """Return the marketplace source identifier for this adapter."""
        ...

    @abstractmethod
    async def fetch(self) -> list[RawProduct]:
        """Fetch the full product catalogue from the marketplace.

        Returns:
            A list of raw product records collected at the current time.

        Raises:
            aiohttp.ClientError: On network-level failures (triggers retry logic).
            StructureChangedError: When the page structure no longer matches the
                expected format (stops retry immediately).
        """
        ...
