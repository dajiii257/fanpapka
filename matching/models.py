"""
Data models for the Matching Service.
"""

from dataclasses import dataclass


@dataclass
class Deal:
    name: str
    category: str
    fanpay_price: float
    playrock_price: float
    price_diff_abs: float
    price_diff_pct: float
    attributes: dict
    fanpay_id: int
    playrock_id: int
