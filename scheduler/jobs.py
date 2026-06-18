import asyncio
import logging
from datetime import datetime, timezone, timedelta
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from src.parser.service import ParserService
from src.matching.service import MatchingService
from src.database import get_db

logger = logging.getLogger(__name__)

PARSE_INTERVAL_MINUTES = 60
STALE_THRESHOLD_HOURS = 3


async def run_parse_and_match():
    """Запускает полный цикл: парсинг + сопоставление товаров."""
    parser = ParserService()
    matcher = MatchingService()

    results = await parser.run_full_cycle()
    logger.info("Parse cycle complete: %s", results)

    matched = await matcher.match_products()
    logger.info("Matched %d product pairs", matched)


async def check_and_run_if_stale():
    """
    При старте проверяет: если последний успешный парсинг был >3 часов назад
    (или вообще не было) — запускает внеплановый цикл немедленно.
    """
    async with await get_db() as db:
        cursor = await db.execute(
            "SELECT MAX(finished_at) as last FROM parse_logs WHERE status = 'success'"
        )
        row = await cursor.fetchone()

    last_str = row["last"] if row else None

    if not last_str:
        logger.info("No successful parse found. Running initial parse cycle.")
        await run_parse_and_match()
        return

    try:
        last_dt = datetime.fromisoformat(last_str)
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        logger.warning("Could not parse last parse timestamp: %s", last_str)
        await run_parse_and_match()
        return

    now = datetime.now(tz=timezone.utc)
    if (now - last_dt) > timedelta(hours=STALE_THRESHOLD_HOURS):
        logger.info("Data is stale (%s). Running unscheduled parse cycle.", last_str)
        await run_parse_and_match()


def create_scheduler() -> AsyncIOScheduler:
    """Создаёт и возвращает настроенный планировщик."""
    scheduler = AsyncIOScheduler()
    scheduler.add_job(
        run_parse_and_match,
        trigger="interval",
        minutes=PARSE_INTERVAL_MINUTES,
        id="parse_and_match",
        replace_existing=True,
    )
    return scheduler
