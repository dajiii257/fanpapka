"""
Точка входа: запускает Telegram-бот, планировщик APScheduler и FastAPI /health.
"""
import asyncio
import logging
import os
import uvicorn
from fastapi import FastAPI
from dotenv import load_dotenv

from src.database import init_db
from src.bot.handler import create_application
from src.scheduler.jobs import create_scheduler, check_and_run_if_stale
from src.api.health import router as health_router

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# FastAPI app
fastapi_app = FastAPI(title="FanPay-PlayRock Analyzer")
fastapi_app.include_router(health_router)

PORT = int(os.getenv("PORT", "8080"))


async def main():
    # 1. Инициализация БД
    await init_db()
    logger.info("Database initialized")

    # 2. Планировщик
    scheduler = create_scheduler()
    scheduler.start()
    logger.info("Scheduler started")

    # 3. Проверка устаревших данных и начальный парсинг если нужно
    asyncio.create_task(check_and_run_if_stale())

    # 4. Telegram бот (polling)
    telegram_app = create_application()
    await telegram_app.initialize()
    await telegram_app.start()
    await telegram_app.updater.start_polling(drop_pending_updates=True)
    logger.info("Telegram bot started")

    # 5. FastAPI через uvicorn в том же event loop
    config = uvicorn.Config(fastapi_app, host="0.0.0.0", port=PORT, log_level="warning")
    server = uvicorn.Server(config)

    try:
        await server.serve()
    finally:
        await telegram_app.updater.stop()
        await telegram_app.stop()
        await telegram_app.shutdown()
        scheduler.shutdown()
        logger.info("Shutdown complete")


if __name__ == "__main__":
    asyncio.run(main())
