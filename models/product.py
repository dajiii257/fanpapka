"""
Data models for the FanPay–PlayRock Analyzer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class MarketplaceSource(str, Enum):
    """Supported marketplace sources."""

    FANPAY = "fanpay"
    PLAYROCK = "playrock"


@dataclass
class RawProduct:
    """Raw product data as collected from a marketplace adapter."""

    source: MarketplaceSource
    external_id: str | None
    name: str
    category: str
    price: float
    attributes: dict
    collected_at: datetime
    currency: str = "RUB"


@dataclass
class Product:
    """Normalised product stored in the database."""

    source: MarketplaceSource
    external_id: str | None
    name: str
    category: str
    price: float
    attributes: dict
    collected_at: datetime
    currency: str = "RUB"
    id: int | None = None
    normalized_name: str = ""
    only_on_source: bool = False


@dataclass
class ParseResult:
    """Result of a single parse cycle."""

    source: MarketplaceSource
    status: str
    records_count: int
    started_at: datetime
    error_msg: str | None = None
    finished_at: datetime | None = None
