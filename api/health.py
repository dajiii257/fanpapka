from fastapi import APIRouter
from src.database import get_db

router = APIRouter()


@router.get("/health")
async def health_check():
    """
    Возвращает статус системы:
    - parser_status: "ok" | "error" | "unknown"
    - last_update: ISO8601 timestamp последнего успешного парсинга или null
    - product_count: количество товаров в БД
    - matched_count: количество сопоставленных пар
    """
    async with await get_db() as db:
        # Статус последнего парсинга
        cursor = await db.execute(
            "SELECT status, finished_at FROM parse_logs ORDER BY id DESC LIMIT 1"
        )
        last_log = await cursor.fetchone()

        # Количество товаров
        cursor = await db.execute("SELECT COUNT(*) as cnt FROM products")
        prod_row = await cursor.fetchone()

        # Количество сопоставленных пар
        cursor = await db.execute("SELECT COUNT(*) as cnt FROM matched_products")
        match_row = await cursor.fetchone()

    parser_status = "unknown"
    last_update = None

    if last_log:
        parser_status = "ok" if last_log["status"] == "success" else "error"
        last_update = last_log["finished_at"]

    return {
        "parser_status": parser_status,
        "last_update": last_update,
        "product_count": prod_row["cnt"] if prod_row else 0,
        "matched_count": match_row["cnt"] if match_row else 0,
    }
