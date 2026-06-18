"""
FunPay (fanpay) marketplace adapter.

Использует неофициальную библиотеку FunPayAPI для получения лотов с funpay.com.
Требует переменной окружения FUNPAY_GOLDEN_KEY.

pip install FunPayAPI
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor

from src.models.product import MarketplaceSource, RawProduct
from src.parser.base import MarketplaceAdapter
from src.parser.exceptions import StructureChangedError

logger = logging.getLogger(__name__)

# Категории игр для поиска на FunPay (ID подкатегорий)
# Brawl Stars аккаунты на FunPay — subcategory id 240 (примерный, уточняется)
_GAME_CATEGORIES = {
    "Brawl Stars": {"subcategory_id": 240, "type": "accounts"},
    "Clash Royale": {"subcategory_id": 128, "type": "accounts"},
    "PUBG Mobile": {"subcategory_id": 125, "type": "accounts"},
    "Free Fire": {"subcategory_id": 172, "type": "accounts"},
    "Genshin Impact": {"subcategory_id": 638, "type": "accounts"},
}

_MAX_LOTS_PER_CATEGORY = 50
_EXECUTOR = ThreadPoolExecutor(max_workers=2)


def _fetch_funpay_lots_sync(golden_key: str) -> list[dict]:
    """
    Синхронная функция получения лотов через FunPayAPI.
    Запускается в отдельном потоке чтобы не блокировать asyncio.
    """
    try:
        from FunPayAPI import Account
    except ImportError:
        logger.error(
            "FunPayAPI не установлен. Выполните: pip install FunPayAPI"
        )
        return []

    try:
        acc = Account(golden_key).get()
    except Exception as exc:
        logger.error("FunPay авторизация не удалась: %s", exc)
        raise

    lots: list[dict] = []
    collected_at = datetime.now(tz=timezone.utc).isoformat()

    for game_name, meta in _GAME_CATEGORIES.items():
        try:
            subcategory = acc.get_subcategory(
                meta["type"],
                meta["subcategory_id"]
            )
            if not subcategory:
                continue

            count = 0
            for lot in subcategory.get_lots():
                if count >= _MAX_LOTS_PER_CATEGORY:
                    break

                try:
                    price = float(lot.price) if lot.price else None
                    if price is None:
                        continue

                    # Извлекаем атрибуты из описания лота
                    description = (lot.description or "").lower()
                    attributes = _extract_attributes(description, game_name)

                    lots.append({
                        "external_id": str(lot.id),
                        "name": lot.title or f"{game_name} аккаунт",
                        "category": game_name,
                        "price": price,
                        "currency": "RUB",
                        "attributes": attributes,
                        "collected_at": collected_at,
                    })
                    count += 1
                except Exception as e:
                    logger.debug("Ошибка парсинга лота: %s", e)
                    continue

        except Exception as exc:
            logger.warning("Ошибка получения категории %s: %s", game_name, exc)
            continue

    return lots


def _extract_attributes(description: str, game_name: str) -> dict:
    """
    Извлекает числовые атрибуты из текстового описания лота.
    """
    import re
    attrs = {}

    if "brawl stars" in game_name.lower() or "brawl" in description:
        # Количество бойцов
        m = re.search(r"(\d+)\s*(?:бойц|brawler)", description)
        if m:
            attrs["brawlers"] = int(m.group(1))

        # Трофеи
        m = re.search(r"(\d+[\s,.]?\d*)\s*(?:трофе|trophy|trophies)", description)
        if m:
            val = m.group(1).replace(" ", "").replace(",", "")
            try:
                attrs["trophies"] = int(float(val))
            except ValueError:
                pass

        # Уровень
        m = re.search(r"(?:уровень|level|lvl)[:\s]*(\d+)", description)
        if m:
            attrs["level"] = int(m.group(1))

        # Гемы
        m = re.search(r"(\d+)\s*(?:гем|gem)", description)
        if m:
            attrs["gems"] = int(m.group(1))

    elif "clash royale" in game_name.lower():
        m = re.search(r"(\d+)\s*(?:карт|card)", description)
        if m:
            attrs["cards"] = int(m.group(1))
        m = re.search(r"(\d+[\s,.]?\d*)\s*(?:трофе|trophy)", description)
        if m:
            val = m.group(1).replace(" ", "").replace(",", "")
            try:
                attrs["trophies"] = int(float(val))
            except ValueError:
                pass

    elif "pubg" in game_name.lower():
        m = re.search(r"(\w+)\s*(?:уровень|tier|rank)", description)
        if m:
            attrs["rank"] = m.group(1)

    return attrs


class FanPayAdapter(MarketplaceAdapter):
    """
    Адаптер для FunPay (funpay.com) через библиотеку FunPayAPI.

    Golden Key берётся из переменной окружения FUNPAY_GOLDEN_KEY.
    Получается из cookies браузера после входа на funpay.com.
    """

    def __init__(self) -> None:
        self._golden_key: str = os.getenv("FUNPAY_GOLDEN_KEY", "")

    @property
    def source(self) -> MarketplaceSource:
        return MarketplaceSource.FANPAY

    async def fetch(self) -> list[RawProduct]:
        """
        Получает лоты с FunPay асинхронно через ThreadPoolExecutor.

        Raises:
            httpx.HTTPError: При сетевых ошибках.
            StructureChangedError: При изменении структуры API.
        """
        if not self._golden_key:
            logger.warning(
                "FUNPAY_GOLDEN_KEY не задан — FunPay адаптер вернёт пустой результат. "
                "Получи golden_key из cookies funpay.com и добавь в .env"
            )
            return []

        try:
            loop = asyncio.get_event_loop()
            raw_lots = await loop.run_in_executor(
                _EXECUTOR,
                _fetch_funpay_lots_sync,
                self._golden_key,
            )
        except (KeyError, AttributeError, IndexError) as exc:
            raise StructureChangedError(
                f"FunPay API structure changed: {exc}"
            ) from exc
        except Exception as exc:
            # Пробрасываем как есть — ParserService обработает retry
            logger.error("FunPay fetch error: %s", exc)
            raise

        collected_at = datetime.now(tz=timezone.utc)
        products: list[RawProduct] = []

        for lot in raw_lots:
            try:
                products.append(
                    RawProduct(
                        source=MarketplaceSource.FANPAY,
                        external_id=lot["external_id"],
                        name=lot["name"],
                        category=lot["category"],
                        price=lot["price"],
                        currency=lot.get("currency", "RUB"),
                        attributes=lot.get("attributes", {}),
                        collected_at=collected_at,
                    )
                )
            except (KeyError, TypeError) as exc:
                logger.debug("Ошибка создания RawProduct: %s", exc)
                continue

        logger.info("FunPay adapter fetched %d lots", len(products))
        return products
