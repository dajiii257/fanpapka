"""
TelegramBotHandler — Telegram-бот для анализа цен FanPay vs PlayRock.

Навигация через InlineKeyboardMarkup / InlineKeyboardButton.
Контекст сессии: последние 10 сообщений, dict по user_id (без TTL).
"""

import asyncio
import json
import logging
import os

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from src.database import get_db
from src.llm.service import LLMAnalystService
from src.matching.service import MatchingService

load_dotenv()

TELEGRAM_TOKEN: str = os.getenv("TELEGRAM_TOKEN", "")

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Глобальное состояние сессий
# ---------------------------------------------------------------------------

# user_id → текущее состояние ("main_menu", "waiting_compare", ...)
user_states: dict[int, str] = {}

# user_id → список сообщений [{"role": "user"|"assistant", "content": str}]
user_sessions: dict[int, list[dict]] = {}

# Глобальные сервисы
llm_service = LLMAnalystService()
matching_service = MatchingService()

# ---------------------------------------------------------------------------
# Страницы инструкций
# ---------------------------------------------------------------------------

INSTRUCTIONS_PAGES = [
    (
        "📖 Инструкции (1/3)\n\n"
        "🔍 Сравнить товар — введи название товара, бот найдёт его на FanPay и PlayRock "
        "и покажет разницу цен.\n\n"
        "📊 Топ выгодных сделок — список товаров, где FanPay дешевле PlayRock. "
        "Отсортированы по выгоде."
    ),
    (
        "📖 Инструкции (2/3)\n\n"
        "📈 Анализ категории — введи название категории (например \"Brawl Stars\"), "
        "ИИ проанализирует цены и атрибуты товаров.\n\n"
        "📉 Анализ спроса — ИИ определит, какие категории товаров наиболее популярны "
        "и как формируются цены."
    ),
    (
        "📖 Инструкции (3/3)\n\n"
        "🤖 Спросить аналитика — напиши любой вопрос в свободной форме. "
        "ИИ ответит на основе реальных данных каталога.\n\n"
        "💡 Пример: \"Почему аккаунты Brawl Stars с 50+ бойцами стоят дороже?\""
    ),
]

INSTRUCTIONS_TOTAL = len(INSTRUCTIONS_PAGES)

# ---------------------------------------------------------------------------
# Клавиатуры
# ---------------------------------------------------------------------------


def get_main_menu_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура главного меню."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔍 Сравнить товар", callback_data="compare"),
                InlineKeyboardButton("📊 Топ выгодных сделок", callback_data="top_10"),
            ],
            [
                InlineKeyboardButton("📈 Анализ категории", callback_data="analyze"),
                InlineKeyboardButton("📉 Анализ спроса", callback_data="demand"),
            ],
            [
                InlineKeyboardButton("🤖 Спросить аналитика", callback_data="free_query"),
                InlineKeyboardButton("📖 Инструкции", callback_data="instructions_1"),
            ],
        ]
    )


def get_back_keyboard() -> InlineKeyboardMarkup:
    """Кнопка возврата в главное меню."""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("← Назад", callback_data="main_menu")]]
    )


def get_instructions_keyboard(page: int, total: int = INSTRUCTIONS_TOTAL) -> InlineKeyboardMarkup:
    """
    Клавиатура навигации по страницам инструкций.

    Кнопка "◀ Пред" скрыта на первой странице.
    Кнопка "След ▶" скрыта на последней странице.
    """
    nav_row: list[InlineKeyboardButton] = []

    if page > 1:
        nav_row.append(
            InlineKeyboardButton("◀ Пред", callback_data=f"instructions_{page - 1}")
        )
    else:
        # Заглушка для симметрии (невидимая кнопка)
        nav_row.append(InlineKeyboardButton("◀ Пред", callback_data="noop"))

    nav_row.append(
        InlineKeyboardButton(f"{page}/{total}", callback_data="noop")
    )

    if page < total:
        nav_row.append(
            InlineKeyboardButton("След ▶", callback_data=f"instructions_{page + 1}")
        )
    else:
        nav_row.append(InlineKeyboardButton("След ▶", callback_data="noop"))

    return InlineKeyboardMarkup(
        [
            nav_row,
            [InlineKeyboardButton("← Назад", callback_data="main_menu")],
        ]
    )


# ---------------------------------------------------------------------------
# Управление сессией
# ---------------------------------------------------------------------------


def update_session(user_id: int, role: str, content: str) -> None:
    """
    Добавляет сообщение в сессию пользователя.
    Хранит не более 10 последних сообщений.
    """
    if user_id not in user_sessions:
        user_sessions[user_id] = []
    user_sessions[user_id].append({"role": role, "content": content})
    user_sessions[user_id] = user_sessions[user_id][-10:]


def get_session(user_id: int) -> list[dict]:
    """Возвращает историю диалога пользователя."""
    return user_sessions.get(user_id, [])


# ---------------------------------------------------------------------------
# Вспомогательные функции форматирования
# ---------------------------------------------------------------------------


def _format_compare_result(
    name: str,
    fanpay_price: float | None,
    playrock_price: float | None,
    attrs: dict,
) -> str:
    """Форматирует результат сравнения товара."""
    attrs_str = ", ".join(f"{k}: {v}" for k, v in attrs.items()) if attrs else "—"

    if fanpay_price is not None and playrock_price is not None:
        diff_abs = abs(fanpay_price - playrock_price)
        max_price = max(fanpay_price, playrock_price)
        diff_pct = (diff_abs / max_price * 100) if max_price > 0 else 0.0
        cheaper_on = "FanPay" if fanpay_price < playrock_price else (
            "PlayRock" if playrock_price < fanpay_price else "одинаково"
        )
        return (
            f"📦 *{name}*\n"
            f"━━━━━━━━━━━━━━━\n"
            f"FanPay: {fanpay_price:.0f} ₽\n"
            f"PlayRock: {playrock_price:.0f} ₽\n"
            f"💰 Выгоднее на: {cheaper_on}\n"
            f"📉 Разница: {diff_abs:.0f} ₽ ({diff_pct:.1f}%)\n"
            f"━━━━━━━━━━━━━━━\n"
            f"🏷️ Атрибуты: {attrs_str}"
        )
    elif fanpay_price is not None:
        return (
            f"📦 *{name}*\n"
            f"━━━━━━━━━━━━━━━\n"
            f"FanPay: {fanpay_price:.0f} ₽\n"
            f"PlayRock: нет данных\n"
            f"━━━━━━━━━━━━━━━\n"
            f"🏷️ Атрибуты: {attrs_str}"
        )
    elif playrock_price is not None:
        return (
            f"📦 *{name}*\n"
            f"━━━━━━━━━━━━━━━\n"
            f"FanPay: нет данных\n"
            f"PlayRock: {playrock_price:.0f} ₽\n"
            f"━━━━━━━━━━━━━━━\n"
            f"🏷️ Атрибуты: {attrs_str}"
        )
    else:
        return f"📦 *{name}*\n━━━━━━━━━━━━━━━\nЦены не найдены\n🏷️ Атрибуты: {attrs_str}"


async def _find_product_comparison(query_text: str) -> tuple[str | None, dict]:
    """
    Ищет товар в БД по имени и собирает данные с обеих площадок.

    Возвращает (error_message, result_dict) где result_dict содержит:
    name, fanpay_price, playrock_price, attrs.
    """
    async with await get_db() as db:
        cursor = await db.execute(
            """
            SELECT id, source, name, price, attributes
            FROM products
            WHERE LOWER(name) LIKE ?
            ORDER BY source
            LIMIT 20
            """,
            (f"%{query_text.lower()}%",),
        )
        rows = await cursor.fetchall()

    if not rows:
        return "not_found", {}

    # Группируем по нормализованному имени
    fanpay_row = None
    playrock_row = None

    for row in rows:
        if row["source"] == "fanpay" and fanpay_row is None:
            fanpay_row = row
        elif row["source"] == "playrock" and playrock_row is None:
            playrock_row = row

    # Если есть хотя бы один результат
    reference_row = fanpay_row or playrock_row
    if reference_row is None:
        return "not_found", {}

    try:
        attrs = (
            json.loads(reference_row["attributes"])
            if reference_row["attributes"]
            else {}
        )
    except (json.JSONDecodeError, TypeError):
        attrs = {}

    return None, {
        "name": reference_row["name"],
        "fanpay_price": float(fanpay_row["price"]) if fanpay_row else None,
        "playrock_price": float(playrock_row["price"]) if playrock_row else None,
        "attrs": attrs,
    }


# ---------------------------------------------------------------------------
# Обработчики
# ---------------------------------------------------------------------------


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик команды /start — отображает главное меню."""
    user_id = update.effective_user.id
    user_states[user_id] = "main_menu"

    text = (
        "👋 Добро пожаловать!\n\n"
        "Я аналитик цен цифровых товаров FanPay vs PlayRock.\n"
        "Выбери действие:"
    )
    await update.message.reply_text(text, reply_markup=get_main_menu_keyboard())


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Единая точка обработки всех InlineKeyboard callback-запросов.

    Обрабатывает:
    - "main_menu"         → главное меню
    - "compare"           → запрос ввода названия товара
    - "top_10"            → топ-10 выгодных сделок + LLM отчёт
    - "analyze"           → запрос ввода категории
    - "demand"            → анализ спроса
    - "free_query"        → запрос свободного вопроса
    - "instructions_N"    → страница N инструкций (1..3)
    - "noop"              → ничего не делать (кнопка-заглушка)
    """
    query = update.callback_query
    await query.answer()

    data = query.data or ""
    user_id = query.from_user.id
    lang = llm_service.detect_language(query.from_user.language_code or "ru")

    # --- Главное меню ---
    if data == "main_menu":
        user_states[user_id] = "main_menu"
        await query.edit_message_text(
            "👋 Главное меню. Выбери действие:",
            reply_markup=get_main_menu_keyboard(),
        )

    # --- Заглушка (кнопка-индикатор) ---
    elif data == "noop":
        pass

    # --- Инструкции ---
    elif data.startswith("instructions_"):
        try:
            page = int(data.split("_")[1])
        except (IndexError, ValueError):
            page = 1

        page = max(1, min(page, INSTRUCTIONS_TOTAL))
        user_states[user_id] = f"instructions_page_{page}"
        page_text = INSTRUCTIONS_PAGES[page - 1]  # 0-based index

        await query.edit_message_text(
            page_text,
            reply_markup=get_instructions_keyboard(page),
        )

    # --- Сравнить товар ---
    elif data == "compare":
        user_states[user_id] = "waiting_compare"
        await query.edit_message_text(
            "🔍 Введи название товара для сравнения цен на FanPay и PlayRock:",
            reply_markup=get_back_keyboard(),
        )

    # --- Топ выгодных сделок ---
    elif data == "top_10":
        user_states[user_id] = "main_menu"
        await query.edit_message_text("⏳ Загружаю топ выгодных сделок…")

        try:
            deals = await matching_service.get_top_deals(10)
        except Exception as e:
            logger.error("Ошибка при получении топ сделок: %s", e)
            await query.edit_message_text(
                "❌ Не удалось загрузить сделки. Попробуй позже.",
                reply_markup=get_back_keyboard(),
            )
            return

        if not deals:
            await query.edit_message_text(
                "😔 Выгодных сделок не найдено.\n\nЗапустите парсинг каталога для обновления данных.",
                reply_markup=get_back_keyboard(),
            )
            return

        # Список из БД
        lines = ["📊 *Топ выгодных сделок* (FanPay дешевле PlayRock):\n"]
        for i, deal in enumerate(deals, 1):
            lines.append(
                f"{i}\\. *{deal['name']}*\n"
                f"   FanPay: {deal['fanpay_price']:.0f} ₽ | "
                f"PlayRock: {deal['playrock_price']:.0f} ₽\n"
                f"   💰 Выгода: {deal['price_diff_pct']:.1f}% "
                f"({deal['price_diff_abs']:.0f} ₽)"
            )

        list_text = "\n".join(lines)

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "🤖 Анализ от ИИ", callback_data="top_deals_ai"
                    )
                ],
                [InlineKeyboardButton("← Назад", callback_data="main_menu")],
            ]
        )
        await query.edit_message_text(
            list_text[:4096],
            parse_mode="Markdown",
            reply_markup=keyboard,
        )

    # --- LLM анализ топ сделок ---
    elif data == "top_deals_ai":
        await query.edit_message_text("🤖 ИИ анализирует сделки, подождите…")
        try:
            report = await asyncio.wait_for(
                llm_service.get_top_deals_report(10, lang), timeout=60
            )
        except asyncio.TimeoutError:
            report = "⏳ Превышено время ожидания ответа от ИИ. Попробуйте позже."
        except Exception as e:
            logger.error("Ошибка LLM анализа сделок: %s", e)
            report = "❌ Ошибка при анализе. Попробуйте позже."

        await query.edit_message_text(
            report[:4096],
            reply_markup=get_back_keyboard(),
        )

    # --- Анализ категории ---
    elif data == "analyze":
        user_states[user_id] = "waiting_analyze"
        await query.edit_message_text(
            "📈 Введи название категории для анализа:\n\n"
            "_Например: Brawl Stars, Clash Royale, PUBG Mobile_",
            parse_mode="Markdown",
            reply_markup=get_back_keyboard(),
        )

    # --- Анализ спроса ---
    elif data == "demand":
        user_states[user_id] = "main_menu"
        await query.edit_message_text("📉 Анализирую спрос, подождите…")

        try:
            report = await asyncio.wait_for(
                llm_service.analyze_demand(lang), timeout=60
            )
        except asyncio.TimeoutError:
            report = "⏳ Превышено время ожидания ответа от ИИ. Попробуйте позже."
        except Exception as e:
            logger.error("Ошибка анализа спроса: %s", e)
            report = "❌ Ошибка при анализе спроса. Попробуйте позже."

        await query.edit_message_text(
            report[:4096],
            reply_markup=get_back_keyboard(),
        )

    # --- Спросить аналитика (свободный вопрос) ---
    elif data == "free_query":
        user_states[user_id] = "waiting_free_query"
        await query.edit_message_text(
            "🤖 Задай любой вопрос об аналитике товаров!\n\n"
            "_Например: \"Почему аккаунты Brawl Stars с 50+ бойцами стоят дороже?\"_",
            parse_mode="Markdown",
            reply_markup=get_back_keyboard(),
        )

    else:
        logger.warning("Неизвестный callback_data: %s", data)


async def message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Обработчик текстовых сообщений.

    Поведение зависит от текущего состояния пользователя:
    - "waiting_compare"    → compare_product
    - "waiting_analyze"    → analyze_category
    - "waiting_free_query" → free_query
    - иначе                → free_query (fallback)
    """
    user_id = update.effective_user.id
    text = (update.message.text or "").strip()
    lang = llm_service.detect_language(text)
    state = user_states.get(user_id, "main_menu")

    if not text:
        return

    if state == "waiting_compare":
        user_states[user_id] = "main_menu"
        await _handle_compare(update, text)

    elif state == "waiting_analyze":
        user_states[user_id] = "main_menu"
        await _handle_analyze(update, text, lang)

    elif state == "waiting_free_query":
        user_states[user_id] = "main_menu"
        await _handle_free_query(update, text, user_id, lang)

    else:
        # Fallback — любой текст идёт в LLM
        await _handle_free_query(update, text, user_id, lang)


# ---------------------------------------------------------------------------
# Внутренние обработчики действий
# ---------------------------------------------------------------------------


async def _handle_compare(update: Update, query_text: str) -> None:
    """
    Поиск товара по названию и отображение сравнения цен.
    Таймаут: 10 секунд.
    """
    msg = await update.message.reply_text("⏳ Ищу товар…")

    try:
        error, result = await asyncio.wait_for(
            _find_product_comparison(query_text), timeout=10
        )
    except asyncio.TimeoutError:
        await msg.edit_text(
            "⏳ Запрос занял слишком много времени. Попробуй позже.",
            reply_markup=get_back_keyboard(),
        )
        return
    except Exception as e:
        logger.error("Ошибка при поиске товара: %s", e)
        await msg.edit_text(
            "❌ Ошибка при поиске. Попробуй позже.",
            reply_markup=get_back_keyboard(),
        )
        return

    if error == "not_found" or not result:
        await msg.edit_text(
            "Товар не найден. Попробуй другое название.",
            reply_markup=get_back_keyboard(),
        )
        return

    response_text = _format_compare_result(
        name=result["name"],
        fanpay_price=result["fanpay_price"],
        playrock_price=result["playrock_price"],
        attrs=result["attrs"],
    )

    await msg.edit_text(
        response_text,
        parse_mode="Markdown",
        reply_markup=get_back_keyboard(),
    )


async def _handle_analyze(update: Update, category: str, lang: str) -> None:
    """
    LLM-анализ категории.
    Таймаут: 30 секунд.
    """
    msg = await update.message.reply_text(
        f"📈 Анализирую категорию «{category}»…"
    )

    try:
        report = await asyncio.wait_for(
            llm_service.analyze_category(category, lang), timeout=30
        )
    except asyncio.TimeoutError:
        report = "⏳ Превышено время ожидания анализа. Попробуйте позже."
    except Exception as e:
        logger.error("Ошибка при анализе категории: %s", e)
        report = "❌ Ошибка при анализе категории. Попробуйте позже."

    await msg.edit_text(
        report[:4096],
        reply_markup=get_back_keyboard(),
    )


async def _handle_free_query(
    update: Update, question: str, user_id: int, lang: str
) -> None:
    """
    Свободный вопрос к LLM-аналитику.
    Таймаут: 30 секунд.
    """
    update_session(user_id, "user", question)
    session_ctx = get_session(user_id)

    msg = await update.message.reply_text("🤖 Думаю над ответом…")

    try:
        reply = await asyncio.wait_for(
            llm_service.free_query(question, session_ctx, lang), timeout=30
        )
    except asyncio.TimeoutError:
        reply = "⏳ Превышено время ожидания. Попробуй позже."
    except Exception as e:
        logger.error("Ошибка free_query: %s", e)
        reply = "❌ Ошибка при получении ответа. Попробуй позже."

    update_session(user_id, "assistant", reply)

    await msg.edit_text(
        reply[:4096],
        reply_markup=get_back_keyboard(),
    )


# ---------------------------------------------------------------------------
# Фабрика приложения
# ---------------------------------------------------------------------------


def create_application() -> Application:
    """
    Создаёт и настраивает Telegram Application.

    Токен читается из переменной окружения TELEGRAM_TOKEN.
    """
    app = Application.builder().token(TELEGRAM_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(button_callback))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, message_handler)
    )

    return app


# ---------------------------------------------------------------------------
# TelegramBotHandler — класс-обёртка для тестирования и расширения
# ---------------------------------------------------------------------------


class TelegramBotHandler:
    """
    Обёртка над глобальными обработчиками для удобства тестирования
    и использования в других модулях.
    """

    def __init__(self) -> None:
        self.llm = llm_service
        self.matching = matching_service

    def get_session_context(self, user_id: int) -> list[dict]:
        """Возвращает историю диалога для пользователя."""
        return get_session(user_id)

    def update_session_context(self, user_id: int, role: str, content: str) -> None:
        """
        Добавляет сообщение в историю диалога.
        Хранит не более 10 последних сообщений.
        """
        update_session(user_id, role, content)

    async def start(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Обработчик /start."""
        await start(update, context)

    async def handle_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Обработчик inline-кнопок."""
        await button_callback(update, context)

    async def handle_message(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Обработчик текстовых сообщений."""
        await message_handler(update, context)
