"""
MatchingService — сопоставление товаров FanPay и PlayRock,
вычисление ценовых расхождений и поиск топ-сделок.
"""

import json
import re
from datetime import datetime, timezone

from src.database import get_db
from src.matching.models import Deal


class MatchingService:
    """Service for matching products between FanPay and PlayRock marketplaces."""

    def __init__(self, similarity_threshold: float = 0.85) -> None:
        self.similarity_threshold = similarity_threshold

    # ------------------------------------------------------------------
    # Normalisation
    # ------------------------------------------------------------------

    def normalize_name(self, name: str) -> str:
        """
        Normalise a product name:
        - lowercase
        - remove everything except letters, digits and spaces
        - strip leading/trailing whitespace
        """
        name = name.lower()
        name = re.sub(r"[^\w\s]", " ", name, flags=re.UNICODE)
        # keep only letters, digits and single spaces
        name = re.sub(r"[^a-z0-9а-яёa-z\s]", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"\s+", " ", name).strip()
        return name

    # ------------------------------------------------------------------
    # Similarity
    # ------------------------------------------------------------------

    def compute_attribute_similarity(self, a: dict, b: dict) -> float:
        """
        Jaccard-like similarity over numeric attributes.

        For each shared numeric key k:
            score_k = 1 - abs(a[k] - b[k]) / max(abs(a[k]), abs(b[k]), 1)

        Returns the mean of per-key scores, or 0.0 if there are no shared keys.
        """
        if not a or not b:
            return 0.0

        shared_keys = set(a.keys()) & set(b.keys())
        # keep only keys whose values are numeric on both sides
        numeric_keys = [
            k
            for k in shared_keys
            if isinstance(a[k], (int, float)) and isinstance(b[k], (int, float))
        ]

        if not numeric_keys:
            return 0.0

        total = 0.0
        for k in numeric_keys:
            val_a = float(a[k])
            val_b = float(b[k])
            denom = max(abs(val_a), abs(val_b), 1.0)
            score = 1.0 - abs(val_a - val_b) / denom
            total += score

        return total / len(numeric_keys)

    # ------------------------------------------------------------------
    # Matching
    # ------------------------------------------------------------------

    async def match_products(self) -> int:
        """
        Load all products from the DB, group by category, then:
        - For each (fanpay, playrock) pair in the same category compute similarity.
        - If similarity >= threshold → INSERT into matched_products.
        - Products without a match → UPDATE products SET only_on_source = 1.

        Returns the number of matched pairs created.
        """
        async with await get_db() as db:
            # Fetch all products
            cursor = await db.execute(
                "SELECT id, source, name, normalized_name, category, price, attributes "
                "FROM products"
            )
            rows = await cursor.fetchall()

        # Organise products by category and source
        # Structure: {category: {"fanpay": [...], "playrock": [...]}}
        by_category: dict[str, dict[str, list[dict]]] = {}
        for row in rows:
            cat = row["category"] or "__unknown__"
            src = row["source"]
            by_category.setdefault(cat, {"fanpay": [], "playrock": []})
            if src in ("fanpay", "playrock"):
                try:
                    attrs = json.loads(row["attributes"]) if row["attributes"] else {}
                except (json.JSONDecodeError, TypeError):
                    attrs = {}
                by_category[cat][src].append(
                    {
                        "id": row["id"],
                        "name": row["name"],
                        "normalized_name": row["normalized_name"],
                        "price": row["price"],
                        "attributes": attrs,
                    }
                )

        matched_fanpay_ids: set[int] = set()
        matched_playrock_ids: set[int] = set()
        pairs: list[dict] = []

        for cat, sources in by_category.items():
            fanpay_products = sources.get("fanpay", [])
            playrock_products = sources.get("playrock", [])

            for fp in fanpay_products:
                for pr in playrock_products:
                    # Name similarity via normalised name comparison
                    name_sim = self._name_similarity(
                        fp["normalized_name"], pr["normalized_name"]
                    )
                    attr_sim = self.compute_attribute_similarity(
                        fp["attributes"], pr["attributes"]
                    )

                    # Combine: if attributes are available use weighted average,
                    # otherwise rely entirely on name similarity
                    if fp["attributes"] and pr["attributes"]:
                        similarity = 0.5 * name_sim + 0.5 * attr_sim
                    else:
                        similarity = name_sim

                    if similarity >= self.similarity_threshold:
                        price_diff = self.compute_price_diff(fp["price"], pr["price"])
                        pairs.append(
                            {
                                "fanpay_id": fp["id"],
                                "playrock_id": pr["id"],
                                "similarity_score": similarity,
                                "price_diff_abs": price_diff["abs_diff"],
                                "price_diff_pct": price_diff["pct_diff"],
                                "cheaper_on": price_diff["cheaper_on"],
                            }
                        )
                        matched_fanpay_ids.add(fp["id"])
                        matched_playrock_ids.add(pr["id"])

        # Persist matched pairs and mark unmatched products
        now_iso = datetime.now(timezone.utc).isoformat()
        async with await get_db() as db:
            for pair in pairs:
                await db.execute(
                    """
                    INSERT INTO matched_products
                        (fanpay_id, playrock_id, similarity_score,
                         price_diff_abs, price_diff_pct, cheaper_on, matched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pair["fanpay_id"],
                        pair["playrock_id"],
                        pair["similarity_score"],
                        pair["price_diff_abs"],
                        pair["price_diff_pct"],
                        pair["cheaper_on"],
                        now_iso,
                    ),
                )

            # Mark unmatched products as only_on_source
            all_fanpay_ids = {
                p["id"]
                for src_map in by_category.values()
                for p in src_map.get("fanpay", [])
            }
            all_playrock_ids = {
                p["id"]
                for src_map in by_category.values()
                for p in src_map.get("playrock", [])
            }

            unmatched_ids = (all_fanpay_ids - matched_fanpay_ids) | (
                all_playrock_ids - matched_playrock_ids
            )

            for uid in unmatched_ids:
                await db.execute(
                    "UPDATE products SET only_on_source = 1 WHERE id = ?",
                    (uid,),
                )

            await db.commit()

        return len(pairs)

    # ------------------------------------------------------------------
    # Price diff
    # ------------------------------------------------------------------

    def compute_price_diff(
        self, fanpay_price: float, playrock_price: float
    ) -> dict:
        """
        Compute price difference metrics between two prices.

        Returns:
            {
                "abs_diff": float,      # |fanpay_price - playrock_price|
                "pct_diff": float,      # abs_diff / max(fanpay_price, playrock_price) * 100
                "cheaper_on": str,      # "fanpay" | "playrock" | "equal"
            }
        """
        abs_diff = abs(fanpay_price - playrock_price)
        max_price = max(fanpay_price, playrock_price)
        pct_diff = (abs_diff / max_price * 100) if max_price > 0 else 0.0

        if fanpay_price < playrock_price:
            cheaper_on = "fanpay"
        elif playrock_price < fanpay_price:
            cheaper_on = "playrock"
        else:
            cheaper_on = "equal"

        return {
            "abs_diff": abs_diff,
            "pct_diff": pct_diff,
            "cheaper_on": cheaper_on,
        }

    # ------------------------------------------------------------------
    # Top deals
    # ------------------------------------------------------------------

    async def get_top_deals(self, limit: int = 10) -> list[dict]:
        """
        Return the top `limit` deals where FanPay is cheaper than PlayRock,
        ordered by price_diff_pct descending.

        Each dict contains:
            fanpay_price, playrock_price, price_diff_abs, price_diff_pct,
            name, category, attributes, fanpay_id, playrock_id
        """
        async with await get_db() as db:
            cursor = await db.execute(
                """
                SELECT
                    mp.fanpay_id,
                    mp.playrock_id,
                    mp.price_diff_abs,
                    mp.price_diff_pct,
                    fp.price         AS fanpay_price,
                    pr.price         AS playrock_price,
                    fp.name          AS name,
                    fp.category      AS category,
                    fp.attributes    AS attributes
                FROM matched_products mp
                JOIN products fp ON fp.id = mp.fanpay_id
                JOIN products pr ON pr.id = mp.playrock_id
                WHERE mp.cheaper_on = 'fanpay'
                ORDER BY mp.price_diff_pct DESC
                LIMIT ?
                """,
                (limit,),
            )
            rows = await cursor.fetchall()

        deals: list[dict] = []
        for row in rows:
            try:
                attributes = (
                    json.loads(row["attributes"]) if row["attributes"] else {}
                )
            except (json.JSONDecodeError, TypeError):
                attributes = {}

            deals.append(
                {
                    "fanpay_id": row["fanpay_id"],
                    "playrock_id": row["playrock_id"],
                    "fanpay_price": row["fanpay_price"],
                    "playrock_price": row["playrock_price"],
                    "price_diff_abs": row["price_diff_abs"],
                    "price_diff_pct": row["price_diff_pct"],
                    "name": row["name"],
                    "category": row["category"],
                    "attributes": attributes,
                }
            )

        return deals

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _name_similarity(a: str, b: str) -> float:
        """
        Simple token-overlap (Jaccard) similarity between two normalised names.
        """
        if not a and not b:
            return 1.0
        if not a or not b:
            return 0.0

        tokens_a = set(a.split())
        tokens_b = set(b.split())
        intersection = tokens_a & tokens_b
        union = tokens_a | tokens_b
        return len(intersection) / len(union) if union else 0.0
