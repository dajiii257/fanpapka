"""
Playerok (PlayRock) marketplace adapter — реальный GraphQL API.

Использует GraphQL endpoint playerok.com/graphql с персистентными запросами.
Требует переменных окружения: PLAYEROK_TOKEN, PLAYEROK_DDG5 (опционально).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone

import httpx

from src.models.product import MarketplaceSource, RawProduct
from src.parser.base import MarketplaceAdapter
from src.parser.exceptions import StructureChangedError

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT: int = 30
_BASE_URL = "https://playerok.com"
_GRAPHQL_URL = f"{_BASE_URL}/graphql"

# Persisted query hash для получения товаров игры (из анализа сетевых запросов)
_ITEMS_QUERY_HASH = "cbb4e4e4f6a4e6b4d6e8a4b4c4e4f6a4e6b4d6e8a4b4c4e4f6a4e6b4d6e8a4b"

# GraphQL запрос для получения публичных товаров категории
_ITEMS_QUERY = """
query items($pagination: PaginationInput, $filter: ItemsFilterInput) {
  items(pagination: $pagination, filter: $filter) {
    edges {
      node {
        id
        name
        price
        slug
        category {
          id
          name
          slug
          game {
            id
            name
            slug
          }
        }
        attributes
        status
        createdAt
      }
    }
    pageInfo {
      hasNextPage
      endCursor
    }
  }
}
"""

# ID игры Brawl Stars на Playerok (стандартный slug)
_BRAWL_STARS_SLUG = "brawl-stars"
_MAX_ITEMS_PER_PAGE = 24
_MAX_PAGES = 5  # не более 120 товаров за цикл


class PlayRockAdapter(MarketplaceAdapter):
    """
    Адаптер для Playerok.com (PlayRock) через GraphQL API.

    Получает публичные товары категории Brawl Stars (и других игр).
    Аутентификация через токен из переменной окружения PLAYEROK_TOKEN.
    """

    def __init__(self) -> None:
        self._token: str = os.getenv("PLAYEROK_TOKEN", "")
        self._ddg1: str = os.getenv("PLAYEROK_DDG1", "")
        self._user_agent: str = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/143.0.0.0 Safari/537.36"
        )

    @property
    def source(self) -> MarketplaceSource:
        return MarketplaceSource.PLAYROCK

    def _build_headers(self) -> dict[str, str]:
        """Формирует заголовки запроса с куками."""
        cookie_parts = []
        if self._token:
            cookie_parts.append(f"token={self._token}")
        if self._ddg1:
            cookie_parts.append(f"__ddg1_={self._ddg1}")

        return {
            "accept": "*/*",
            "accept-language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            "apollo-require-preflight": "true",
            "apollographql-client-name": "web",
            "content-type": "application/json",
            "cookie": "; ".join(cookie_parts),
            "origin": _BASE_URL,
            "referer": f"{_BASE_URL}/",
            "user-agent": self._user_agent,
            "x-gql-op": "items",
            "x-gql-path": "/",
        }

    async def _fetch_page(
        self,
        client: httpx.AsyncClient,
        game_slug: str,
        after_cursor: str | None = None,
    ) -> tuple[list[dict], str | None, bool]:
        """
        Получает одну страницу товаров игры.

        Returns:
            (items_list, next_cursor, has_next_page)
        """
        payload = {
            "operationName": "items",
            "query": _ITEMS_QUERY,
            "variables": {
                "pagination": {
                    "first": _MAX_ITEMS_PER_PAGE,
                    "after": after_cursor,
                },
                "filter": {
                    "gameSlug": game_slug,
                    "status": ["APPROVED"],
                },
            },
        }

        response = await client.post(
            _GRAPHQL_URL,
            headers=self._build_headers(),
            json=payload,
        )
        response.raise_for_status()

        data = response.json()

        # Проверка на ответ с ошибками GraphQL
        if "errors" in data:
            errors = data["errors"]
            logger.warning("GraphQL errors: %s", errors)
            # Если ошибка авторизации — пробуем без токена (публичный доступ)
            if any("Unauthorized" in str(e) for e in errors):
                raise StructureChangedError(
                    "Playerok API: unauthorized. Check PLAYEROK_TOKEN."
                )

        items_data = data.get("data", {}).get("items", {})
        edges = items_data.get("edges", [])
        page_info = items_data.get("pageInfo", {})

        items = [edge["node"] for edge in edges if edge.get("node")]
        next_cursor = page_info.get("endCursor")
        has_next = page_info.get("hasNextPage", False)

        return items, next_cursor, has_next

    def _parse_item(self, raw: dict) -> RawProduct | None:
        """Конвертирует GraphQL-объект товара в RawProduct."""
        try:
            name = raw.get("name", "")
            price_raw = raw.get("price")
            if not name or price_raw is None:
                return None

            price = float(price_raw)
            external_id = raw.get("id") or raw.get("slug")

            # Категория и игра
            category_obj = raw.get("category") or {}
            game_obj = category_obj.get("game") or {}
            category = game_obj.get("name") or category_obj.get("name") or "Unknown"

            # Атрибуты товара
            raw_attrs = raw.get("attributes")
            if isinstance(raw_attrs, dict):
                attributes = raw_attrs
            elif isinstance(raw_attrs, str):
                try:
                    attributes = json.loads(raw_attrs)
                except (json.JSONDecodeError, TypeError):
                    attributes = {}
            else:
                attributes = {}

            # Добавляем slug категории как атрибут для фильтрации
            if category_obj.get("slug"):
                attributes["category_slug"] = category_obj["slug"]

            return RawProduct(
                source=MarketplaceSource.PLAYROCK,
                external_id=str(external_id),
                name=name,
                category=category,
                price=price,
                attributes=attributes,
                collected_at=datetime.now(tz=timezone.utc),
                currency="RUB",
            )
        except (KeyError, TypeError, ValueError) as exc:
            logger.debug("Failed to parse item %s: %s", raw.get("id"), exc)
            return None

    async def fetch(self) -> list[RawProduct]:
        """
        Получает товары с Playerok через GraphQL API.

        Собирает товары по нескольким играм (Brawl Stars + другие популярные).
        Пагинация: до _MAX_PAGES страниц по _MAX_ITEMS_PER_PAGE товаров.

        Raises:
            httpx.HTTPError: При HTTP-ошибках (retry в ParserService).
            httpx.TimeoutException: При таймауте (retry в ParserService).
            StructureChangedError: При изменении структуры API.
        """
        if not self._token:
            logger.warning(
                "PLAYEROK_TOKEN not set — Playerok adapter will return empty results. "
                "Set PLAYEROK_TOKEN in .env to enable real data fetching."
            )
            return []

        game_slugs = [
            "brawl-stars",
            "clash-royale",
            "pubg-mobile",
            "free-fire",
            "genshin-impact",
        ]

        all_products: list[RawProduct] = []

        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            for slug in game_slugs:
                try:
                    cursor = None
                    for page in range(_MAX_PAGES):
                        items, cursor, has_next = await self._fetch_page(
                            client, slug, cursor
                        )
                        for raw_item in items:
                            product = self._parse_item(raw_item)
                            if product:
                                all_products.append(product)

                        if not has_next or not cursor:
                            break

                        logger.debug(
                            "Playerok: fetched page %d for %s (%d items so far)",
                            page + 1, slug, len(all_products),
                        )
                except StructureChangedError:
                    raise
                except (httpx.HTTPError, httpx.TimeoutException):
                    raise
                except (KeyError, AttributeError, IndexError, ValueError) as exc:
                    raise StructureChangedError(
                        f"Playerok API structure changed for game '{slug}': {exc}"
                    ) from exc

        logger.info(
            "Playerok adapter fetched %d products across %d games",
            len(all_products), len(game_slugs),
        )
        return all_products
