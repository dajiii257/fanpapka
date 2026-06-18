"""
LLMAnalystService — аналитик цифровых товаров на базе Groq LLM API.

Использует RAG-подход: передаёт в LLM только релевантный срез каталога.
"""

import asyncio
import json
import os

import httpx
from dotenv import load_dotenv

from src.database import get_db
from src.matching.service import MatchingService

load_dotenv()

# ---------------------------------------------------------------------------
# Константы
# ---------------------------------------------------------------------------

GROQ_BASE_URL: str = os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1")
GROQ_MODEL: str = os.getenv("GROQ_MODEL", "llama-3.1-8b-instant")
GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "")

_SYSTEM_PROMPT_TEMPLATE = (
    "Ты — аналитик цифровых товаров. Твоя задача — анализировать данные о ценах на товары "
    "с маркетплейсов FanPay и PlayRock и давать точные, полезные выводы.\n"
    "Опирайся ТОЛЬКО на предоставленные данные каталога, не используй внешние знания о ценах.\n"
    "Всегда указывай источник данных (FanPay / PlayRock / оба).\n"
    "Отвечай на {lang_label} языке."
)

_LANG_LABELS = {
    "ru": "русском",
    "en": "английском",
}

_TIMEOUT_MSG = "Превышено время ожидания ответа от LLM. Попробуйте позже."

_MAX_CONTEXT_PRODUCTS = 50


class LLMAnalystService:
    """Аналитический сервис на базе LLM для цифровых товаров FanPay / PlayRock."""

    def __init__(self) -> None:
        self.api_key: str = GROQ_API_KEY
        self.base_url: str = GROQ_BASE_URL.rstrip("/")
        self.model: str = GROQ_MODEL
        self._matching_service = MatchingService()

    # ------------------------------------------------------------------
    # Вспомогательные методы
    # ------------------------------------------------------------------

    def detect_language(self, text: str) -> str:
        """
        Определяет язык текста по доле кириллических символов.

        Если более 50 % буквенных символов — кириллица, возвращает 'ru',
        иначе — 'en'.
        """
        if not text:
            return "en"

        cyrillic_count = sum(
            1 for ch in text if "\u0400" <= ch <= "\u04ff"
        )
        letter_count = sum(1 for ch in text if ch.isalpha())

        if letter_count == 0:
            return "en"

        return "ru" if cyrillic_count / letter_count > 0.5 else "en"

    def build_context_prompt(
        self, products: list[dict], warning: str = ""
    ) -> str:
        """
        Формирует строку контекста из списка продуктов для передачи в LLM.

        Если ``warning`` не пустой — добавляет его в начало.
        Обрезает список до MAX_CONTEXT_PRODUCTS товаров.
        """
        parts: list[str] = []

        if warning:
            parts.append(warning)

        catalog_data = products[:_MAX_CONTEXT_PRODUCTS]
        parts.append("Данные каталога:\n" + json.dumps(catalog_data, ensure_ascii=False, indent=2))

        return "\n\n".join(parts)

    def _build_system_prompt(self, lang: str) -> str:
        lang_label = _LANG_LABELS.get(lang, "русском")
        return _SYSTEM_PROMPT_TEMPLATE.format(lang_label=lang_label)

    # ------------------------------------------------------------------
    # Вызов LLM
    # ------------------------------------------------------------------

    async def _call_llm(self, system_prompt: str, user_message: str) -> str:
        """
        Выполняет POST-запрос к Groq API.

        При HTTP 429 или 5xx — повторяет 1 раз через 2 секунды.
        При TimeoutException — возвращает сообщение об ошибке.
        """
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            "max_tokens": 1024,
        }

        async def _do_request() -> str:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.post(url, headers=headers, json=payload)
                response.raise_for_status()
                data = response.json()
                return data["choices"][0]["message"]["content"]

        try:
            return await _do_request()
        except httpx.TimeoutException:
            return _TIMEOUT_MSG
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status == 429 or status >= 500:
                # Retry once after 2 seconds
                await asyncio.sleep(2)
                try:
                    return await _do_request()
                except httpx.TimeoutException:
                    return _TIMEOUT_MSG
                except httpx.HTTPStatusError as retry_exc:
                    return (
                        f"Ошибка LLM API ({retry_exc.response.status_code}). "
                        "Попробуйте позже."
                    )
                except Exception as retry_exc:
                    return f"Ошибка при повторном запросе к LLM: {retry_exc}"
            return f"Ошибка LLM API ({status}). Попробуйте позже."
        except Exception as exc:
            return f"Непредвиденная ошибка LLM: {exc}"

    # ------------------------------------------------------------------
    # Аналитические методы
    # ------------------------------------------------------------------

    async def analyze_product(self, product_id: int, lang: str = "ru") -> str:
        """
        Загружает продукт из БД (таблицы products + matched_products)
        и просит LLM объяснить ценообразование.
        """
        async with await get_db() as db:
            # Получаем данные основного товара
            cursor = await db.execute(
                "SELECT id, source, name, category, price, currency, attributes, collected_at "
                "FROM products WHERE id = ?",
                (product_id,),
            )
            row = await cursor.fetchone()

        if row is None:
            return f"Товар с id={product_id} не найден в каталоге."

        try:
            attrs = json.loads(row["attributes"]) if row["attributes"] else {}
        except (json.JSONDecodeError, TypeError):
            attrs = {}

        product_data = {
            "id": row["id"],
            "source": row["source"],
            "name": row["name"],
            "category": row["category"],
            "price": row["price"],
            "currency": row["currency"],
            "attributes": attrs,
            "collected_at": row["collected_at"],
        }

        # Ищем сопоставленную пару
        async with await get_db() as db:
            if row["source"] == "fanpay":
                cursor = await db.execute(
                    """
                    SELECT mp.price_diff_abs, mp.price_diff_pct, mp.cheaper_on,
                           pr.price AS paired_price, pr.source AS paired_source,
                           pr.name  AS paired_name
                    FROM matched_products mp
                    JOIN products pr ON pr.id = mp.playrock_id
                    WHERE mp.fanpay_id = ?
                    LIMIT 1
                    """,
                    (product_id,),
                )
            else:
                cursor = await db.execute(
                    """
                    SELECT mp.price_diff_abs, mp.price_diff_pct, mp.cheaper_on,
                           fp.price AS paired_price, fp.source AS paired_source,
                           fp.name  AS paired_name
                    FROM matched_products mp
                    JOIN products fp ON fp.id = mp.fanpay_id
                    WHERE mp.playrock_id = ?
                    LIMIT 1
                    """,
                    (product_id,),
                )
            pair_row = await cursor.fetchone()

        if pair_row:
            product_data["paired_product"] = {
                "source": pair_row["paired_source"],
                "name": pair_row["paired_name"],
                "price": pair_row["paired_price"],
                "price_diff_abs": pair_row["price_diff_abs"],
                "price_diff_pct": pair_row["price_diff_pct"],
                "cheaper_on": pair_row["cheaper_on"],
            }

        system_prompt = self._build_system_prompt(lang)
        context = self.build_context_prompt([product_data])
        user_message = (
            f"{context}\n\n"
            "Объясни ценообразование данного товара: почему такая цена, "
            "есть ли аналог на другой площадке, где выгоднее купить."
        )

        return await self._call_llm(system_prompt, user_message)

    async def analyze_category(self, category: str, lang: str = "ru") -> str:
        """
        Загружает все товары категории из БД (оба источника) и просит LLM
        найти закономерности цена ↔ атрибуты.

        Если товаров менее 10 — добавляет предупреждение в промпт.
        """
        async with await get_db() as db:
            cursor = await db.execute(
                """
                SELECT p.id, p.source, p.name, p.category, p.price, p.currency,
                       p.attributes, p.collected_at
                FROM products p
                WHERE p.category = ?
                ORDER BY p.source, p.price
                """,
                (category,),
            )
            rows = await cursor.fetchall()

        products: list[dict] = []
        for row in rows:
            try:
                attrs = json.loads(row["attributes"]) if row["attributes"] else {}
            except (json.JSONDecodeError, TypeError):
                attrs = {}
            products.append(
                {
                    "id": row["id"],
                    "source": row["source"],
                    "name": row["name"],
                    "category": row["category"],
                    "price": row["price"],
                    "currency": row["currency"],
                    "attributes": attrs,
                    "collected_at": row["collected_at"],
                }
            )

        warning = ""
        if len(products) < 10:
            warning = (
                f"⚠️ Внимание: в категории '{category}' найдено только {len(products)} "
                "товаров. Выводы могут быть недостаточно достоверными."
            )

        if not products:
            return f"Товары в категории '{category}' не найдены."

        system_prompt = self._build_system_prompt(lang)
        context = self.build_context_prompt(products, warning=warning)
        user_message = (
            f"{context}\n\n"
            f"Проанализируй товары категории '{category}': найди закономерности "
            "между ценой и атрибутами товаров, сравни цены FanPay и PlayRock."
        )

        return await self._call_llm(system_prompt, user_message)

    async def get_top_deals_report(self, n: int = 10, lang: str = "ru") -> str:
        """
        Получает топ-N сделок через MatchingService и просит LLM сформировать
        отчёт с объяснением каждой позиции.
        """
        deals = await self._matching_service.get_top_deals(limit=n)

        if not deals:
            return "Топ-сделки не найдены. Возможно, сопоставление ещё не выполнялось."

        system_prompt = self._build_system_prompt(lang)
        context = self.build_context_prompt(deals)
        user_message = (
            f"{context}\n\n"
            f"Сформируй подробный отчёт по топ-{n} выгодным сделкам: "
            "для каждой позиции объясни, почему она выгодна, "
            "насколько велика разница цен и что это означает для покупателя."
        )

        return await self._call_llm(system_prompt, user_message)

    async def analyze_demand(self, lang: str = "ru") -> str:
        """
        Загружает статистику категорий (COUNT и AVG price) из БД и просит LLM
        сделать вывод о популярных категориях.
        """
        async with await get_db() as db:
            cursor = await db.execute(
                """
                SELECT category,
                       COUNT(*)      AS product_count,
                       AVG(price)    AS avg_price,
                       MIN(price)    AS min_price,
                       MAX(price)    AS max_price,
                       source
                FROM products
                GROUP BY category, source
                ORDER BY product_count DESC
                """
            )
            rows = await cursor.fetchall()

        if not rows:
            return "Данные о категориях отсутствуют. Запустите парсинг каталога."

        stats: list[dict] = [
            {
                "category": row["category"],
                "source": row["source"],
                "product_count": row["product_count"],
                "avg_price": round(row["avg_price"], 2) if row["avg_price"] else None,
                "min_price": row["min_price"],
                "max_price": row["max_price"],
            }
            for row in rows
        ]

        system_prompt = self._build_system_prompt(lang)
        context = self.build_context_prompt(stats)
        user_message = (
            f"{context}\n\n"
            "Проанализируй статистику категорий: какие категории наиболее популярны "
            "(по количеству товаров), каков ценовой диапазон, есть ли аномалии. "
            "Сделай выводы о спросе и ценовой политике."
        )

        return await self._call_llm(system_prompt, user_message)

    async def free_query(
        self,
        question: str,
        context: list[dict],
        lang: str = "ru",
    ) -> str:
        """
        Отвечает на произвольный вопрос пользователя.

        ``context`` — история диалога в формате
        ``[{"role": "user"|"assistant", "content": str}, ...]``.

        Загружает релевантные данные из БД по ключевым словам вопроса.
        """
        # Простая стратегия релевантного поиска: извлекаем слова длиннее 3 символов
        keywords = [
            w.lower().strip(".,!?\"'()[]")
            for w in question.split()
            if len(w) > 3
        ]

        products: list[dict] = []
        if keywords:
            async with await get_db() as db:
                # Ищем товары по совпадению с ключевыми словами в имени / категории
                placeholders = " OR ".join(
                    ["LOWER(name) LIKE ? OR LOWER(category) LIKE ?"] * len(keywords)
                )
                params: list[str] = []
                for kw in keywords:
                    params.extend([f"%{kw}%", f"%{kw}%"])

                query = (
                    f"SELECT id, source, name, category, price, currency, attributes "
                    f"FROM products WHERE {placeholders} "
                    f"ORDER BY source, category LIMIT {_MAX_CONTEXT_PRODUCTS}"
                )
                cursor = await db.execute(query, params)
                rows = await cursor.fetchall()

            for row in rows:
                try:
                    attrs = json.loads(row["attributes"]) if row["attributes"] else {}
                except (json.JSONDecodeError, TypeError):
                    attrs = {}
                products.append(
                    {
                        "id": row["id"],
                        "source": row["source"],
                        "name": row["name"],
                        "category": row["category"],
                        "price": row["price"],
                        "currency": row["currency"],
                        "attributes": attrs,
                    }
                )

        # Если ничего не нашли по ключевым словам — берём выборку последних товаров
        if not products:
            async with await get_db() as db:
                cursor = await db.execute(
                    "SELECT id, source, name, category, price, currency, attributes "
                    "FROM products ORDER BY id DESC LIMIT 20"
                )
                rows = await cursor.fetchall()
            for row in rows:
                try:
                    attrs = json.loads(row["attributes"]) if row["attributes"] else {}
                except (json.JSONDecodeError, TypeError):
                    attrs = {}
                products.append(
                    {
                        "id": row["id"],
                        "source": row["source"],
                        "name": row["name"],
                        "category": row["category"],
                        "price": row["price"],
                        "currency": row["currency"],
                        "attributes": attrs,
                    }
                )

        catalog_context = self.build_context_prompt(products)

        # Формируем историю диалога как текст
        history_lines: list[str] = []
        for msg in context:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            prefix = "Пользователь" if role == "user" else "Ассистент"
            history_lines.append(f"{prefix}: {content}")

        history_text = "\n".join(history_lines)

        system_prompt = self._build_system_prompt(lang)
        user_message_parts = [catalog_context]
        if history_text:
            user_message_parts.append(f"История диалога:\n{history_text}")
        user_message_parts.append(f"Вопрос: {question}")

        user_message = "\n\n".join(user_message_parts)

        return await self._call_llm(system_prompt, user_message)
