"""
ParserService — orchestrates marketplace adapters and persists results.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import httpx

from src.database import get_db
from src.models.product import MarketplaceSource, ParseResult, RawProduct
from src.parser.base import MarketplaceAdapter
from src.parser.exceptions import StructureChangedError
from src.parser.fanpay_adapter import FanPayAdapter
from src.parser.playrock_adapter import PlayRockAdapter

logger = logging.getLogger(__name__)

_RETRY_ATTEMPTS: int = 3
_RETRY_DELAY_SECONDS: int = 300  # 5 minutes

_ADMIN_LOG_PATH: Path = Path("admin_notifications.log")


class ParserService:
    """Orchestrates parsing cycles for all marketplace adapters.

    Args:
        admin_chat_id: Optional Telegram chat ID for admin notifications.
            Currently only used as a label in log messages; actual Telegram
            delivery is not implemented yet.
    """

    def __init__(self, admin_chat_id: str | None = None) -> None:
        self._admin_chat_id = admin_chat_id
        self._adapters: list[MarketplaceAdapter] = [
            FanPayAdapter(),
            PlayRockAdapter(),
        ]

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def run_full_cycle(self) -> list[ParseResult]:
        """Run a full parse cycle across all adapters.

        For each adapter:
          - Fetch products (with retry on HTTP errors).
          - Save them to the database.
          - Record the result in ``parse_logs``.

        After all adapters finish, if more than 50 % of them returned an error
        status, ``notify_admin`` is called.

        Returns:
            A list of :class:`~src.models.product.ParseResult` — one per adapter.
        """
        results: list[ParseResult] = []

        for adapter in self._adapters:
            result = await self._parse_source(adapter)
            results.append(result)

        # Notify admin if more than half of the sources failed.
        error_count = sum(1 for r in results if r.status == "error")
        if results and error_count / len(results) > 0.5:
            sources = ", ".join(r.source.value for r in results if r.status == "error")
            await self.notify_admin(
                f"More than 50% of parse sources failed in this cycle: {sources}"
            )

        return results

    async def _parse_source(self, adapter: MarketplaceAdapter) -> ParseResult:
        """Fetch, save, and log results for a single adapter.

        Retry logic:
          - On :class:`httpx.HTTPError` / :class:`httpx.TimeoutException`:
            retry up to ``_RETRY_ATTEMPTS`` times with a ``_RETRY_DELAY_SECONDS``
            sleep between attempts.
          - On :class:`StructureChangedError`: notify admin immediately and
            return an error ``ParseResult`` without retrying.

        Args:
            adapter: The marketplace adapter to run.

        Returns:
            A :class:`~src.models.product.ParseResult` for this source.
        """
        source = adapter.source
        started_at = datetime.now(tz=timezone.utc)
        last_exc: Exception | None = None

        for attempt in range(1, _RETRY_ATTEMPTS + 1):
            try:
                products = await adapter.fetch()
                saved_count = await self.save_products(products, source)
                finished_at = datetime.now(tz=timezone.utc)

                result = ParseResult(
                    source=source,
                    status="success",
                    records_count=saved_count,
                    started_at=started_at,
                    finished_at=finished_at,
                )
                await self._log_parse_result(result)
                return result

            except StructureChangedError as exc:
                finished_at = datetime.now(tz=timezone.utc)
                error_msg = f"Structure changed on {source.value}: {exc}"
                logger.error(error_msg)
                await self.notify_admin(error_msg)

                result = ParseResult(
                    source=source,
                    status="error",
                    records_count=0,
                    started_at=started_at,
                    finished_at=finished_at,
                    error_msg=str(exc),
                )
                await self._log_parse_result(result)
                return result

            except (httpx.HTTPError, httpx.TimeoutException) as exc:
                last_exc = exc
                logger.warning(
                    "%s fetch attempt %d/%d failed: %s",
                    source.value,
                    attempt,
                    _RETRY_ATTEMPTS,
                    exc,
                )
                if attempt < _RETRY_ATTEMPTS:
                    logger.info(
                        "Retrying %s fetch in %d seconds…",
                        source.value,
                        _RETRY_DELAY_SECONDS,
                    )
                    await asyncio.sleep(_RETRY_DELAY_SECONDS)

        # All attempts exhausted.
        finished_at = datetime.now(tz=timezone.utc)
        error_msg = (
            f"All {_RETRY_ATTEMPTS} fetch attempts failed for {source.value}: {last_exc}"
        )
        logger.error(error_msg)
        await self.notify_admin(error_msg)

        result = ParseResult(
            source=source,
            status="error",
            records_count=0,
            started_at=started_at,
            finished_at=finished_at,
            error_msg=str(last_exc),
        )
        await self._log_parse_result(result)
        return result

    async def save_products(
        self,
        products: list[RawProduct],
        source: MarketplaceSource,
    ) -> int:
        """Persist a list of :class:`~src.models.product.RawProduct` to the DB.

        Each product is inserted into the ``products`` table with an empty
        ``normalized_name`` (normalisation happens in the Matching Service).

        Args:
            products: Raw products collected from a marketplace adapter.
            source: The marketplace source (used as a sanity-check label in logs).

        Returns:
            The number of rows actually inserted.
        """
        if not products:
            return 0

        saved = 0
        async with await get_db() as db:
            for product in products:
                try:
                    await db.execute(
                        """
                        INSERT INTO products
                            (source, external_id, name, normalized_name,
                             category, price, currency, attributes,
                             only_on_source, collected_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            product.source.value,
                            product.external_id,
                            product.name,
                            "",  # normalized_name filled by MatchingService
                            product.category,
                            product.price,
                            product.currency,
                            json.dumps(product.attributes, ensure_ascii=False),
                            0,  # only_on_source default False
                            product.collected_at.isoformat(),
                        ),
                    )
                    saved += 1
                except Exception as exc:  # pragma: no cover
                    logger.error(
                        "Failed to save product %s from %s: %s",
                        product.external_id,
                        source.value,
                        exc,
                    )
            await db.commit()

        logger.info("Saved %d products from %s", saved, source.value)
        return saved

    async def notify_admin(self, message: str) -> None:
        """Send an admin notification.

        Currently logs to console and appends to ``admin_notifications.log``.
        Replace with a real Telegram send when bot integration is ready.

        Args:
            message: Human-readable notification text.
        """
        print(f"[ADMIN NOTIFY] {message}")
        try:
            with _ADMIN_LOG_PATH.open("a", encoding="utf-8") as fh:
                timestamp = datetime.now(tz=timezone.utc).isoformat()
                fh.write(f"{timestamp} | {message}\n")
        except OSError as exc:  # pragma: no cover
            logger.error("Could not write to admin_notifications.log: %s", exc)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _log_parse_result(self, result: ParseResult) -> None:
        """Insert a row into the ``parse_logs`` table for the given result.

        Args:
            result: The :class:`~src.models.product.ParseResult` to persist.
        """
        try:
            async with await get_db() as db:
                await db.execute(
                    """
                    INSERT INTO parse_logs
                        (source, status, records_cnt, error_msg,
                         started_at, finished_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        result.source.value,
                        result.status,
                        result.records_count,
                        result.error_msg,
                        result.started_at.isoformat(),
                        result.finished_at.isoformat() if result.finished_at else None,
                    ),
                )
                await db.commit()
        except Exception as exc:  # pragma: no cover
            logger.error("Failed to write parse_log for %s: %s", result.source.value, exc)
