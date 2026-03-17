from __future__ import annotations

import asyncio
import logging
import json
import time
from datetime import datetime, timezone
from typing import List
from zoneinfo import ZoneInfo

from telegram import (
    Update,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)

from config import Config
from spread_scanner import SpreadAlert, SpreadScanner
from storage import Storage
from wallet_storage import (
    PREF_NOTIFY_FILLS,
    PREF_NOTIFY_NEW_ORDERS,
    PREF_NOTIFY_POSITION_CLOSE,
    WalletStorage,
)
from wallet_tracker import (
    WalletActivity,
    WalletTracker,
    UserPosition,
    ClosedPosition,
    fetch_activity_history,
    fetch_positions,
    fetch_closed_positions,
    filter_active_positions,
)
from trading_client import ClosePlan, build_close_plan
from orderbook_client import (
    extract_polymarket_ref,
    fetch_market_tokens_by_slug,
    fetch_event_markets_by_slug,
    fetch_orderbook,
    summarize_top_levels,
)

logger = logging.getLogger(__name__)

DEBUG_LOG_PATH = "debug-8a2b8c.log"
DEBUG_SESSION_ID = "8a2b8c"

def _dbg(hypothesis_id: str, location: str, message: str, data: dict) -> None:
    # #region agent log
    try:
        payload = {
            "sessionId": DEBUG_SESSION_ID,
            "runId": "pre-fix",
            "hypothesisId": hypothesis_id,
            "location": location,
            "message": message,
            "data": data,
            "timestamp": int(time.time() * 1000),
        }
        with open(DEBUG_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except Exception:
        pass
    # #endregion agent log


def _main_keyboard() -> ReplyKeyboardMarkup:
    """
    Reply keyboard with main commands for convenience.
    """
    keyboard = [
        [KeyboardButton("📈 Топ-10 спредов"), KeyboardButton("🗂 Сохранённые ссылки")],
        [KeyboardButton("➕ Добавить кошелёк"), KeyboardButton("👛 Мои кошельки")],
        [KeyboardButton("📊 Открытые позиции"), KeyboardButton("📜 История сделок")],
        [KeyboardButton("⏸ Пауза / ▶️ Продолжить")],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


def _format_alert_message(alert: SpreadAlert) -> str:
    link_part = f"\nСсылка: {alert.url}" if alert.url else ""
    return (
        f"🚨 *Arb alert on Polymarket* 🚨\n\n"
        f"*Рынок*: {alert.market_name}\n"
        f"*Bid*: {alert.bid:.3f}\n"
        f"*Ask*: {alert.ask:.3f}\n"
        f"*Spread*: {alert.spread_cents} центов\n"
        f"*Объём*: {alert.volume:.2f}\n"
        f"*Ликвидность*: {alert.liquidity:.2f}"
        f"{link_part}"
    )


def _format_wallet_activity(ev: WalletActivity, is_my_wallet: bool = False) -> str:
    """Форматирует уведомление об активности кошелька. Для «моего» кошелька — формат ордера."""
    wallet_short = ev.wallet[:10] + "…" + ev.wallet[-8:] if len(ev.wallet) > 22 else ev.wallet
    action = ev.activity_type
    if ev.side and ev.outcome:
        action = f"{ev.side} {ev.outcome}"

    if is_my_wallet:
        # Уведомление по своему кошельку: ордер/сделка
        if ev.activity_type == "TRADE":
            header = "✅ Сработал ордер (исполнен)"
        elif ev.activity_type in ("REDEEM", "MERGE", "SPLIT"):
            header = "✅ Закрытие/изменение позиции"
        else:
            header = "Активность по вашему кошельку"
        lines = [
            header,
            f"Кошелёк: {wallet_short}",
            f"Рынок: {ev.market_title}",
            f"Действие: {action}",
        ]
        if ev.price is not None:
            lines.append(f"Цена: {ev.price:.3f}")
        if ev.size is not None:
            lines.append(f"Количество: {ev.size:.0f}")
        if ev.usdc_size is not None:
            lines.append(f"Объём: ${ev.usdc_size:.2f}")
        lines.append("Статус: Filled")
    else:
        lines = [
            "Новая активность Polymarket",
            f"Кошелёк: {wallet_short}",
            f"Рынок: {ev.market_title}",
            f"Действие: {action}",
        ]
        if ev.price is not None:
            lines.append(f"Цена: {ev.price:.3f}")
        if ev.size is not None:
            lines.append(f"Количество: {ev.size:.0f}")
        if ev.usdc_size is not None:
            lines.append(f"Объём: ${ev.usdc_size:.2f}")

    dt = datetime.fromtimestamp(ev.timestamp, tz=timezone.utc).astimezone(ZoneInfo("Europe/Samara"))
    lines.append(f"Время: {dt.strftime('%H:%M Самара %d.%m.%Y')}")
    if ev.event_slug or ev.slug:
        slug = ev.event_slug or ev.slug
        lines.append(f"Ссылка: https://polymarket.com/event/{slug}")
    return "\n".join(lines)


def _should_notify_my_wallet(activity: WalletActivity, prefs: dict) -> bool:
    """Проверяет, нужно ли слать уведомление по настройкам «моего» кошелька."""
    if activity.activity_type == "TRADE":
        return prefs.get(PREF_NOTIFY_FILLS, True)
    if activity.activity_type in ("REDEEM", "MERGE", "SPLIT"):
        return prefs.get(PREF_NOTIFY_POSITION_CLOSE, True)
    return prefs.get(PREF_NOTIFY_NEW_ORDERS, True)


async def _wallet_poll_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Периодически опрашивает активность кошельков и шлёт уведомления."""
    storage: Storage = context.application.bot_data["storage"]
    if storage.is_paused():
        return
    wallet_storage: WalletStorage = context.application.bot_data["wallet_storage"]
    tracker: WalletTracker = context.application.bot_data["wallet_tracker"]
    try:
        notifications = await tracker.poll_all()
    except Exception:
        logger.exception("Error in wallet activity poll")
        return
    for user_id, activity in notifications:
        my_wallet = wallet_storage.get_my_wallet(user_id)
        is_my = my_wallet and my_wallet.lower() == activity.wallet.lower()
        if is_my:
            prefs = wallet_storage.get_my_wallet_prefs(user_id)
            if not _should_notify_my_wallet(activity, prefs):
                wallet_storage.mark_event_processed(activity.wallet, activity.event_id)
                continue
        text = _format_wallet_activity(activity, is_my_wallet=is_my)
        try:
            await context.bot.send_message(chat_id=user_id, text=text)
            wallet_storage.mark_event_processed(activity.wallet, activity.event_id)
        except Exception:
            logger.exception("Failed to send wallet notification to user %s", user_id)


async def _scan_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    app_data = context.application.bot_data
    scanner: SpreadScanner = app_data["scanner"]
    chat_id: int = app_data["chat_id"]

    try:
        alerts: List[SpreadAlert] = await scanner.scan_for_alerts()
    except Exception:
        logger.exception("Error while scanning markets for alerts")
        return

    if not alerts:
        return

    for alert in alerts:
        text = _format_alert_message(alert)
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=ParseMode.MARKDOWN,
                disable_web_page_preview=False,
            )
        except Exception:
            logger.exception("Failed to send alert message for market %s", alert.market_id)


async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    storage: Storage = context.application.bot_data["storage"]

    paused = storage.is_paused()

    status_text = "⏸ Пауза" if paused else "✅ Активен"

    text = (
        "Привет! Я бот мониторинга спредов Polymarket.\n\n"
        f"Текущий статус: {status_text}\n\n"
        "Доступные команды: /help"
    )
    if update.message:
        await update.message.reply_text(
            text,
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=_main_keyboard(),
        )


async def help_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "📖 Справка по командам (если что-то не работает — начните с /setmywallet)\n\n"
        "Общее:\n"
        "• /start — приветствие и статус бота\n"
        "• /help — эта справка\n"
        "• /status — детали настроек бота\n\n"
        "Спреды (только по кнопке, уведомлений нет):\n"
        "• /markets или кнопка «Топ-10 спредов» — показать топ-10 рынков по спреду\n\n"
        "Пауза уведомлений (активность кошельков):\n"
        "• /pause, /resume или кнопка «Пауза / Продолжить» — включить или выключить все уведомления по кошелькам\n\n"
        "Кошелёк и данные по нему:\n"
        "• /setmywallet 0x... — задать адрес вашего кошелька Polymarket (обязательно для позиций, истории и ордеров)\n"
        "• /wallets — список отслеживаемых кошельков; кнопка «Мои кошельки»\n"
        "• /positions или кнопка «Открытые позиции» — ваши открытые позиции по активным рынкам\n"
        "• /orders_history или «История сделок» — закрытые позиции с профитом\n\n"
        "Стакан (публичный):\n"
        "• /book <ссылка_polymarket> — 5 лучших bid/ask для YES и NO\n\n"
        "Уведомления по своему кошельку:\n"
        "• /mywallet_notify — настройки; /notify_fills, /notify_orders, /notify_position — вкл/выкл по типам\n\n"
        "Другое: /orders — открытые позиции."
    )
    if update.message:
        await update.message.reply_text(text, reply_markup=_main_keyboard())


async def setspread_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Порог больше не настраивается из бота — команда заглушка.
    if update.message:
        await update.message.reply_text(
            "Настройка порога из бота отключена. Я просто показываю топ-10 спредов по рынку.",
            reply_markup=_main_keyboard(),
        )


async def getspread_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(
            "Порог спреда больше не используется в интерфейсе. Я показываю топ-10 по фактическому спреду.",
            reply_markup=_main_keyboard(),
        )


async def wallets_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Показать все отслеживаемые кошельки текущего пользователя.
    """
    if not update.effective_user or not update.message:
        return

    wallet_storage: WalletStorage = context.application.bot_data["wallet_storage"]
    user_id = update.effective_user.id
    wallets = wallet_storage.list_wallets(user_id)

    if not wallets:
        await update.message.reply_text(
            "У тебя пока нет отслеживаемых кошельков.\n"
            "Нажми «➕ Добавить кошелёк» и отправь адрес 0x...",
            reply_markup=_main_keyboard(),
        )
        return

    lines = [f"{idx}. {addr}" for idx, addr in enumerate(wallets, start=1)]
    lines.append("\nЧтобы удалить, отправь сообщение вида:\nудалить 0x...адрес")
    await update.message.reply_text("\n".join(lines), reply_markup=_main_keyboard())


async def setmywallet_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Сохранить основной кошелёк пользователя: /setmywallet 0x..."""
    if not update.effective_user or not update.message or not update.message.text:
        return
    text = update.message.text.strip()
    parts = text.split(maxsplit=1)
    if len(parts) < 2:
        await update.message.reply_text(
            "Укажите адрес: /setmywallet 0x...",
            reply_markup=_main_keyboard(),
        )
        return
    addr = parts[1].strip().lower()
    if not (addr.startswith("0x") and len(addr) == 42 and all(c in "0123456789abcdef" for c in addr[2:])):
        await update.message.reply_text("Нужен валидный адрес: 0x + 40 hex-символов.", reply_markup=_main_keyboard())
        return
    wallet_storage: WalletStorage = context.application.bot_data["wallet_storage"]
    user_id = update.effective_user.id
    wallet_storage.set_my_wallet(user_id, addr)
    await update.message.reply_text(
        f"Основной кошелёк сохранён: {addr[:10]}…{addr[-6:]}.\nПо нему будут уведомления об ордерах и позициях.",
        reply_markup=_main_keyboard(),
    )


async def orders_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показать открытые позиции (текущее состояние). Список ордеров в стакане без API-ключа недоступен."""
    if not update.effective_user or not update.message:
        return
    wallet_storage: WalletStorage = context.application.bot_data["wallet_storage"]
    tracker: WalletTracker = context.application.bot_data["wallet_tracker"]
    my = wallet_storage.get_my_wallet(update.effective_user.id)
    if not my:
        await update.message.reply_text(
            "Сначала укажите свой кошелёк: /setmywallet 0x...",
            reply_markup=_main_keyboard(),
        )
        return
    try:
        session = await tracker._get_session()
        raw_positions = await fetch_positions(session, my, limit=50)
        positions = filter_active_positions(raw_positions or [])
    except Exception as e:
        logger.exception("Failed to fetch open positions for /orders: %s", e)
        await update.message.reply_text(
            "Не удалось загрузить данные. Проверьте интернет и кошелёк: /setmywallet 0x...",
            reply_markup=_main_keyboard(),
        )
        return
    intro = (
        "📋 Открытые позиции (только по ещё не закрытым рынкам):\n"
        "Когда ордер сработает, придёт уведомление. "
        "Ордера в стакане (ещё не исполнились): /open_orders\n\n"
    )
    if not positions:
        await update.message.reply_text(
            intro + "Сейчас открытых позиций по активным рынкам нет. История с профитом: /orders_history",
            reply_markup=_main_keyboard(),
        )
        return
    lines = [intro]
    for i, p in enumerate(positions[:20], start=1):
        line = f"{i}. {p.title[:45]}{'…' if len(p.title) > 45 else ''}\n   {p.outcome} — размер: {p.size:.0f}, ср. цена: {p.avg_price:.3f}"
        if p.cash_pnl is not None:
            line += f", PnL: ${p.cash_pnl:.2f}"
        if p.percent_pnl is not None:
            line += f" ({p.percent_pnl:+.1f}%)"
        lines.append(line)
    lines.append("\nИстория исполненных: /orders_history")
    await update.message.reply_text("\n".join(lines), reply_markup=_main_keyboard())


async def orders_history_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """История закрытых позиций с профитом (realized PnL)."""
    if not update.effective_user or not update.message:
        return
    wallet_storage: WalletStorage = context.application.bot_data["wallet_storage"]
    tracker: WalletTracker = context.application.bot_data["wallet_tracker"]
    my = wallet_storage.get_my_wallet(update.effective_user.id)
    if not my:
        await update.message.reply_text(
            "Сначала укажите свой кошелёк: /setmywallet 0x...",
            reply_markup=_main_keyboard(),
        )
        return
    try:
        session = await tracker._get_session()
        closed = await fetch_closed_positions(session, my, limit=25)
    except Exception as e:
        logger.exception("Failed to fetch closed positions: %s", e)
        await update.message.reply_text(
            "Не удалось загрузить историю. Проверьте интернет и кошелёк: /setmywallet 0x...",
            reply_markup=_main_keyboard(),
        )
        return
    if not closed:
        await update.message.reply_text("История закрытых позиций пуста.")
        return
    lines = ["📜 История сделок (закрытые позиции и профит):\n"]
    for i, p in enumerate(closed[:20], start=1):
        title_short = (p.title[:48] + "…") if len(p.title) > 48 else p.title
        lines.append(f"{i}. {title_short}")
        profit_s = ""
        if p.realized_pnl is not None:
            profit_s = f"Профит: ${p.realized_pnl:+.2f}"
        if p.percent_realized_pnl is not None:
            profit_s += f" ({p.percent_realized_pnl:+.1f}%)"
        if profit_s:
            lines.append(f"   {p.outcome}, ср. цена {p.avg_price:.2f} — {profit_s}")
        else:
            lines.append(f"   {p.outcome}, ср. цена {p.avg_price:.2f}")
    await update.message.reply_text("\n".join(lines), reply_markup=_main_keyboard())


async def positions_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Текущие позиции по моему кошельку."""
    if not update.effective_user or not update.message:
        return
    wallet_storage: WalletStorage = context.application.bot_data["wallet_storage"]
    tracker: WalletTracker = context.application.bot_data["wallet_tracker"]
    my = wallet_storage.get_my_wallet(update.effective_user.id)
    if not my:
        await update.message.reply_text(
            "Сначала укажите свой кошелёк: /setmywallet 0x...",
            reply_markup=_main_keyboard(),
        )
        return
    try:
        session = await tracker._get_session()
        raw_positions = await fetch_positions(session, my, limit=50)
        positions = filter_active_positions(raw_positions or [])
    except Exception as e:
        logger.exception("Failed to fetch positions: %s", e)
        await update.message.reply_text(
            "Не удалось загрузить позиции. Проверьте интернет и что кошелёк задан: /setmywallet 0x...",
            reply_markup=_main_keyboard(),
        )
        return
    if not positions:
        await update.message.reply_text(
            "Нет открытых позиций по активным рынкам (все уже разрешились или позиций не было). При срабатывании ордера придёт уведомление.",
            reply_markup=_main_keyboard(),
        )
        return

    # Кешируем позиции по индексам для последующей команды /close
    indexed: dict[int, dict[str, object]] = {}
    for i, p in enumerate(positions[:50], start=1):
        indexed[i] = {
            "title": p.title,
            "outcome": p.outcome,
            "size": p.size,
            "cur_price": p.cur_price,
        }
    context.user_data["last_positions"] = indexed

    lines = ["📋 Открытые позиции (только активные рынки; при исполнении ордера придёт уведомление):\n"]
    for i, p in enumerate(positions[:20], start=1):
        line = f"{i}. {p.title[:45]}{'…' if len(p.title) > 45 else ''}\n   {p.outcome} — размер: {p.size:.0f}, ср. цена: {p.avg_price:.3f}"
        if p.cash_pnl is not None:
            line += f", PnL: ${p.cash_pnl:.2f}"
        if p.percent_pnl is not None:
            line += f" ({p.percent_pnl:+.1f}%)"
        lines.append(line)
    text = "\n".join(lines)
    # Inline‑кнопка под сообщением для закрытия позиции
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("❌ Закрыть позицию", callback_data="close_position")]]
    )
    await update.message.reply_text(text, reply_markup=keyboard)


async def close_position_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Закрытие позиции по номеру из последнего /positions в режиме dry‑run.
    Использование: /close 1 или через inline‑кнопку.
    """
    if not update.effective_user:
        return

    # Вызов может прийти как команда (/close 1), так и после того,
    # как пользователь отправил номер в обычном сообщении.
    idx: Optional[int] = None
    if context.args:
        try:
            idx = int(context.args[0])
        except ValueError:
            idx = None
    elif update.message and update.message.text:
        try:
            # Например, пользователь просто отправил «1»
            idx = int(update.message.text.strip())
        except ValueError:
            idx = None

    if idx is None:
        if update.message:
            await update.message.reply_text(
                "Использование: /close <номер_из_/positions>, например /close 1",
                reply_markup=_main_keyboard(),
            )
        return

    cached = context.user_data.get("last_positions") or {}
    info = cached.get(idx)
    if not info:
        await update.message.reply_text(
            "Не нашёл такую позицию. Сначала обнови список: /positions, потом выбери номер.",
            reply_markup=_main_keyboard(),
        )
        return

    plan: ClosePlan = build_close_plan(
        title=str(info.get("title", "")),
        outcome=str(info.get("outcome", "")),
        size=float(info.get("size") or 0),
        cur_price=info.get("cur_price"),  # type: ignore[arg-type]
    )

    lines = [
        "🧮 План закрытия позиции (dry‑run, без реальной сделки):",
        f"Позиция #{idx}: {plan.title}",
        f"Сторона: {plan.outcome}",
        f"Размер: {plan.size:.0f}",
    ]
    if plan.est_price is not None:
        lines.append(f"Ориентировочная цена закрытия: {plan.est_price:.3f}")
    else:
        lines.append("Ориентировочную цену закрытия оценить не удалось (нет цены в API).")

    lines.append(
        "\n⚠️ Сейчас это только предварительный режим (dry‑run) — ордер НЕ отправляется на Polymarket."
    )
    lines.append("Когда включим торговый режим, отсюда можно будет закрывать позицию реально.")

    if update.message:
        await update.message.reply_text("\n".join(lines), reply_markup=_main_keyboard())


async def close_position_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Обработка нажатия inline‑кнопки «❌ Закрыть позицию» под списком позиций.
    После этого бот ждёт, что пользователь отправит номер позиции.
    """
    query = update.callback_query
    if not query:
        return
    await query.answer()
    context.user_data["waiting_close_index"] = True
    await query.message.reply_text(
        "Введи номер позиции из последнего списка /positions, например 1.",
        reply_markup=_main_keyboard(),
    )


async def mywallet_notify_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Настройки уведомлений по своему кошельку."""
    if not update.effective_user or not update.message:
        return
    wallet_storage: WalletStorage = context.application.bot_data["wallet_storage"]
    my = wallet_storage.get_my_wallet(update.effective_user.id)
    if not my:
        await update.message.reply_text(
            "Сначала укажите свой кошелёк: /setmywallet 0x...",
            reply_markup=_main_keyboard(),
        )
        return
    prefs = wallet_storage.get_my_wallet_prefs(update.effective_user.id)
    text = (
        "Настройки уведомлений по вашему кошельку:\n"
        f"• Исполнение ордеров: {'вкл' if prefs.get(PREF_NOTIFY_FILLS) else 'выкл'}\n"
        f"• Новые ордера: {'вкл' if prefs.get(PREF_NOTIFY_NEW_ORDERS) else 'выкл'}\n"
        f"• Закрытие позиции: {'вкл' if prefs.get(PREF_NOTIFY_POSITION_CLOSE) else 'выкл'}\n\n"
        "Изменить: /notify_fills, /notify_orders, /notify_position — переключают вкл/выкл."
    )
    await update.message.reply_text(text, reply_markup=_main_keyboard())


async def notify_fills_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    wallet_storage: WalletStorage = context.application.bot_data["wallet_storage"]
    prefs = wallet_storage.get_my_wallet_prefs(update.effective_user.id)
    new_val = not prefs.get(PREF_NOTIFY_FILLS, True)
    wallet_storage.set_my_wallet_prefs(update.effective_user.id, **{PREF_NOTIFY_FILLS: new_val})
    await update.message.reply_text(f"Уведомления об исполнении ордеров: {'вкл' if new_val else 'выкл'}.", reply_markup=_main_keyboard())


async def notify_orders_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    wallet_storage: WalletStorage = context.application.bot_data["wallet_storage"]
    prefs = wallet_storage.get_my_wallet_prefs(update.effective_user.id)
    new_val = not prefs.get(PREF_NOTIFY_NEW_ORDERS, True)
    wallet_storage.set_my_wallet_prefs(update.effective_user.id, **{PREF_NOTIFY_NEW_ORDERS: new_val})
    await update.message.reply_text(f"Уведомления о новых ордерах: {'вкл' if new_val else 'выкл'}.", reply_markup=_main_keyboard())


async def notify_position_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    wallet_storage: WalletStorage = context.application.bot_data["wallet_storage"]
    prefs = wallet_storage.get_my_wallet_prefs(update.effective_user.id)
    new_val = not prefs.get(PREF_NOTIFY_POSITION_CLOSE, True)
    wallet_storage.set_my_wallet_prefs(update.effective_user.id, **{PREF_NOTIFY_POSITION_CLOSE: new_val})
    await update.message.reply_text(f"Уведомления о закрытии позиции: {'вкл' if new_val else 'выкл'}.", reply_markup=_main_keyboard())


async def markets_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    scanner: SpreadScanner = context.application.bot_data["scanner"]

    try:
        markets = await scanner.get_top_spreads(limit=10)
    except Exception:
        logger.exception("Failed to get top markets")
        if update.message:
            await update.message.reply_text("Ошибка при получении рынков.")
        return

    if not markets:
        if update.message:
            await update.message.reply_text("Не удалось получить рынки или активных рынков нет.")
        return

    lines: list[str] = []
    for i, m in enumerate(markets, start=1):
        spread_text = f"{m.spread_cents} центов" if m.spread_cents is not None else "n/a"
        volume_text = f"{m.volume:.2f}" if m.volume is not None else "n/a"
        liq_text = f"{m.liquidity:.2f}" if m.liquidity is not None else "n/a"
        url_part = f"\n{m.url}" if m.url else ""
        lines.append(
            f"{i}. {m.market_name}\n"
            f"   Spread: {spread_text}, Bid: {m.bid}, Ask: {m.ask}\n"
            f"   Объём: {volume_text}, Ликвидность: {liq_text}{url_part}"
        )

    if update.message:
        await update.message.reply_text("\n\n".join(lines))


async def book_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Показать публичный стакан (5 bid / 5 ask) по ссылке на Polymarket.
    По запросу пользователя показываем только YES.
    """
    msg = update.effective_message
    if not msg:
        return

    url = None
    if getattr(context, "args", None):
        url = " ".join(context.args).strip()
    elif getattr(msg, "text", None):
        url = (msg.text or "").strip()

    if not url:
        await msg.reply_text("Использование: /book <ссылка на событие Polymarket>")
        return

    ref = extract_polymarket_ref(url)
    kind = ref[0] if ref else None
    slug = ref[1] if ref else None
    _dbg_d4(
        "H3",
        "telegram_bot.py:book_handler",
        "Ref parsed",
        {"kind": kind, "slug": (slug or "")[:140], "urlHead": (url or "")[:180]},
    )
    _dbg(
        "A",
        "telegram_bot.py:book_handler",
        "Parsed polymarket ref from URL",
        {"urlHead": (url or "")[:160], "kind": kind, "slug": slug},
    )
    if not slug or not kind:
        await msg.reply_text(
            "Не смог распознать ссылку. Пришли ссылку вида polymarket.com/event/.../... или polymarket.com/market/..."
        )
        return

    import aiohttp

    async with aiohttp.ClientSession() as session:
        # Если это ссылка на event — покажем список рынков/исходов внутри события.
        if kind == "event":
            event_markets = await fetch_event_markets_by_slug(session, event_slug=slug, limit=40)
            _dbg_d4(
                "H4",
                "telegram_bot.py:book_handler",
                "Event markets fetched",
                {"slug": (slug or "")[:140], "has": bool(event_markets), "n": len(event_markets or [])},
            )
            if event_markets:
                # Telegram limits callback_data to 64 bytes; slugs can exceed it.
                # Поэтому сохраняем slugs в user_data и передаем только индекс.
                context.user_data["last_event_markets"] = [m.market_slug for m in event_markets[:40]]
                buttons: list[list[InlineKeyboardButton]] = []
                for i, m in enumerate(event_markets[:20], start=1):
                    buttons.append(
                        [InlineKeyboardButton(f"{i}. {m.title}", callback_data=f"event_market_idx:{i}")]
                    )
                try:
                    await msg.reply_text(
                        "В этом событии несколько рынков. Выбери, какой открыть:",
                        reply_markup=InlineKeyboardMarkup(buttons),
                    )
                except Exception as e:
                    logger.exception("Failed to send event selector: %s", e)
                if update.effective_user:
                    storage: Storage = context.application.bot_data["storage"]
                    storage.add_saved_link(update.effective_user.id, url)
                return

        # Обычный случай: ссылка на конкретный market
        mt = await fetch_market_tokens_by_slug(session, market_slug=slug)
        _dbg(
            "B",
            "telegram_bot.py:book_handler",
            "Gamma tokens result",
            {
                "slug": slug,
                "hasMt": bool(mt),
                "outcomesN": len(getattr(mt, "outcomes", []) or []) if mt else 0,
                "hasYes": bool(getattr(mt, "token_yes", None)) if mt else False,
                "hasNo": bool(getattr(mt, "token_no", None)) if mt else False,
            },
        )
        if not mt or (not mt.outcomes and not mt.token_yes and not mt.token_no):
            await msg.reply_text("Не нашёл рынок по этой ссылке (или нет token_id в Gamma).")
            return

        # Если исходов больше 2 — сначала даём выбор, что открыть.
        # По просьбе пользователя, бинарные рынки сразу открываем только YES.
        outcomes = list(mt.outcomes or [])
        if len(outcomes) > 2:
            # callback_data может быть длинным (token_id), поэтому используем индекс и кешируем token_id.
            context.user_data["last_outcomes"] = [token_id for _, token_id in outcomes[:40]]
            buttons: list[list[InlineKeyboardButton]] = []
            for i, (outcome_name, _token_id) in enumerate(outcomes[:20], start=1):
                buttons.append(
                    [InlineKeyboardButton(f"Открыть: {outcome_name}", callback_data=f"book_outcome_idx:{i}")]
                )
            await msg.reply_text(
                f"Выбери исход (контракт), чтобы открыть стакан:\n{mt.title}",
                reply_markup=InlineKeyboardMarkup(buttons),
            )
            # Сохраняем ссылку, чтобы можно было быстро вызвать из меню
            if update.effective_user:
                storage: Storage = context.application.bot_data["storage"]
                storage.add_saved_link(update.effective_user.id, url)
            return

        parts: list[str] = [f"📚 *YES стакан* (топ-5):\n{mt.title}\n"]

        def _fmt_levels(levels: list, *, reverse: bool) -> list[str]:
            """
            Форматируем 5 уровней как "лесенку" (похоже на Polymarket):
            asks сверху (от худшего к лучшему), bids снизу (от лучшего к худшему).
            """
            if not levels:
                return ["(пусто)"]
            items = list(levels)
            if reverse:
                items = list(reversed(items))
            out: list[str] = []
            for lv in items:
                try:
                    usd = lv.price * lv.size
                    out.append(
                        (f"{lv.price:.3f}  × {lv.size:,.0f}  ≈ ${usd:,.2f}").replace(",", " ")
                    )
                except Exception:
                    # На всякий случай, чтобы не падать на странных данных
                    out.append(str(lv))
            return out

        async def _one_yes(token_id: str) -> str:
            book = await fetch_orderbook(session, token_id=token_id)
            if not book:
                return "Не удалось получить стакан."
            bids, asks, best_bid, best_ask, spread_cents = summarize_top_levels(book, n=5)
            lines: list[str] = []
            if best_bid is None or best_ask is None or spread_cents is None:
                return "\n".join(lines + ["Не удалось вычислить best bid/ask."])

            best_bid_size = bids[0].size if bids else None
            best_ask_size = asks[0].size if asks else None
            bid_part = f"{best_bid:.3f}" + (f" × {best_bid_size:.0f}" if best_bid_size is not None else "")
            ask_part = f"{best_ask:.3f}" + (f" × {best_ask_size:.0f}" if best_ask_size is not None else "")
            lines.append(f"BestBid: {bid_part}")
            lines.append(f"BestAsk: {ask_part}")
            lines.append(f"Spread: {spread_cents}¢\n")

            lines.append("ASKS (sell)")
            lines.extend(_fmt_levels(asks, reverse=True))
            lines.append("")
            lines.append("BIDS (buy)")
            lines.extend(_fmt_levels(bids, reverse=False))
            return "\n".join(lines)

        blocks: list[str] = []
        if mt.token_yes:
            blocks.append(await _one_yes(mt.token_yes))
        elif outcomes:
            # Если это не бинарный, но outcomes<=2 — откроем первый как "default"
            blocks.append(await _one_yes(outcomes[0][1]))
        else:
            blocks.append("Не удалось определить token_id для стакана.")

        parts.append("\n\n".join(blocks))
        await msg.reply_text("\n".join(parts), parse_mode=ParseMode.MARKDOWN)
        # Сохраняем ссылку, чтобы можно было быстро вызвать из меню
        if update.effective_user:
            storage: Storage = context.application.bot_data["storage"]
            storage.add_saved_link(update.effective_user.id, url)


async def book_outcome_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Открыть стакан по выбранному исходу (multi-outcome)."""
    query = update.callback_query
    if not query:
        return
    await query.answer()
    data = (query.data or "").strip()
    if not data.startswith("book_outcome_idx:"):
        return
    raw_idx = data.split(":", 1)[1].strip()
    try:
        idx = int(raw_idx)
    except ValueError:
        idx = -1
    tokens = context.user_data.get("last_outcomes") or []
    token_id = tokens[idx - 1] if 1 <= idx <= len(tokens) else None
    if not token_id:
        return

    import aiohttp

    async with aiohttp.ClientSession() as session:
        book = await fetch_orderbook(session, token_id=token_id)
        if not book:
            await query.message.reply_text("Не удалось получить стакан по выбранному исходу.")
            return
        bids, asks, best_bid, best_ask, spread_cents = summarize_top_levels(book, n=5)

        def _fmt(levels: list, *, reverse: bool) -> list[str]:
            if not levels:
                return ["(пусто)"]
            items = list(reversed(levels)) if reverse else list(levels)
            out: list[str] = []
            for lv in items:
                usd = lv.price * lv.size
                out.append((f"{lv.price:.3f}  × {lv.size:,.0f}  ≈ ${usd:,.2f}").replace(",", " "))
            return out

        lines: list[str] = ["📚 *Стакан* (топ-5)\n"]
        if best_bid is not None and best_ask is not None and spread_cents is not None:
            lines.append(f"BestBid: {best_bid:.3f}")
            lines.append(f"BestAsk: {best_ask:.3f}")
            lines.append(f"Spread: {spread_cents}¢\n")
        lines.append("ASKS (sell)")
        lines.extend(_fmt(asks, reverse=True))
        lines.append("")
        lines.append("BIDS (buy)")
        lines.extend(_fmt(bids, reverse=False))
        await query.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)


async def event_market_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Открыть рынок внутри event по индексу из последнего списка."""
    query = update.callback_query
    if not query:
        return
    await query.answer()
    data = (query.data or "").strip()
    if not data.startswith("event_market_idx:"):
        return
    raw_idx = data.split(":", 1)[1].strip()
    try:
        idx = int(raw_idx)
    except ValueError:
        idx = -1
    slugs = context.user_data.get("last_event_markets") or []
    market_slug = slugs[idx - 1] if 1 <= idx <= len(slugs) else None
    if not market_slug:
        return

    import aiohttp

    async with aiohttp.ClientSession() as session:
        mt = await fetch_market_tokens_by_slug(session, market_slug=market_slug)
        if not mt or (not mt.token_yes and not mt.outcomes):
            await query.message.reply_text("Не удалось открыть выбранный рынок (нет token_id).")
            return

        # Открываем только YES (как ты просил)
        token_id = mt.token_yes or (mt.outcomes[0][1] if mt.outcomes else None)
        if not token_id:
            await query.message.reply_text("Не удалось определить token_id для стакана.")
            return

        book = await fetch_orderbook(session, token_id=token_id)
        if not book:
            await query.message.reply_text("Не удалось получить стакан по выбранному рынку.")
            return

        bids, asks, best_bid, best_ask, spread_cents = summarize_top_levels(book, n=5)

        def _fmt(levels: list, *, reverse: bool) -> list[str]:
            if not levels:
                return ["(пусто)"]
            items = list(reversed(levels)) if reverse else list(levels)
            out: list[str] = []
            for lv in items:
                usd = lv.price * lv.size
                out.append((f"{lv.price:.3f}  × {lv.size:,.0f}  ≈ ${usd:,.2f}").replace(",", " "))
            return out

        lines: list[str] = [f"📚 *YES стакан* (топ-5)\n{mt.title}\n"]
        if best_bid is not None and best_ask is not None and spread_cents is not None:
            lines.append(f"BestBid: {best_bid:.3f}")
            lines.append(f"BestAsk: {best_ask:.3f}")
            lines.append(f"Spread: {spread_cents}¢\n")
        lines.append("ASKS (sell)")
        lines.extend(_fmt(asks, reverse=True))
        lines.append("")
        lines.append("BIDS (buy)")
        lines.extend(_fmt(bids, reverse=False))
        await query.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)


async def saved_links_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показать последние сохранённые ссылки Polymarket пользователя."""
    if not update.effective_user or not update.message:
        return
    storage: Storage = context.application.bot_data["storage"]
    links = storage.list_saved_links(update.effective_user.id, limit=10)
    if not links:
        await update.message.reply_text(
            "Сохранённых ссылок пока нет.\n\n"
            "Пришли ссылку на Polymarket (market/event) — я покажу стакан и сохраню её.",
            reply_markup=_main_keyboard(),
        )
        return
    buttons: list[list[InlineKeyboardButton]] = []
    for i, url in enumerate(links, start=1):
        buttons.append([InlineKeyboardButton(f"Открыть #{i}", callback_data=f"saved_link:{i}")])
    buttons.append([InlineKeyboardButton("🗑 Очистить список", callback_data="saved_link:clear")])
    await update.message.reply_text(
        "🗂 Сохранённые ссылки (последние 10):\n\n" + "\n".join([f"{i}. {u}" for i, u in enumerate(links, start=1)]),
        reply_markup=InlineKeyboardMarkup(buttons),
        disable_web_page_preview=True,
    )


async def saved_link_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Inline-кнопки для открытия/очистки сохранённых ссылок."""
    query = update.callback_query
    if not query or not update.effective_user:
        return
    await query.answer()
    data = (query.data or "").strip()
    if data == "saved_link:clear":
        storage: Storage = context.application.bot_data["storage"]
        storage.clear_saved_links(update.effective_user.id)
        await query.message.reply_text("Список сохранённых ссылок очищен.", reply_markup=_main_keyboard())
        return
    if not data.startswith("saved_link:"):
        return
    raw_idx = data.split(":", 1)[1]
    try:
        idx = int(raw_idx)
    except ValueError:
        return
    storage: Storage = context.application.bot_data["storage"]
    links = storage.list_saved_links(update.effective_user.id, limit=50)
    if idx <= 0 or idx > len(links):
        await query.message.reply_text("Не нашёл такую ссылку. Открой список заново: «Сохранённые ссылки».")
        return
    url = links[idx - 1]
    # Покажем стакан по сохранённой ссылке
    if query.message:
        fake_update = update
        # Для book_handler url берётся из context.args
        context.args = [url]
        await book_handler(fake_update, context)


async def top5_spreads_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Используем тот же обработчик, что и для /markets, но ограничиваем до 5.
    scanner: SpreadScanner = context.application.bot_data["scanner"]

    try:
        markets = await scanner.get_top_spreads(limit=5)
    except Exception:
        logger.exception("Failed to get global top-5 markets")
        if update.message:
            await update.message.reply_text("Ошибка при получении топ-5 рынков.")
        return

    if not markets:
        if update.message:
            await update.message.reply_text("Не удалось получить рынки или активных рынков нет.")
        return

    lines: list[str] = []
    for i, m in enumerate(markets, start=1):
        spread_text = f"{m.spread_cents} центов" if m.spread_cents is not None else "n/a"
        volume_text = f"{m.volume:.2f}" if m.volume is not None else "n/a"
        liq_text = f"{m.liquidity:.2f}" if m.liquidity is not None else "n/a"
        url_part = f"\n{m.url}" if m.url else ""
        lines.append(
            f"{i}. {m.market_name}\n"
            f"   Spread: {spread_text}, Bid: {m.bid}, Ask: {m.ask}\n"
            f"   Объём: {volume_text}, Ликвидность: {liq_text}{url_part}"
        )

    if update.message:
        await update.message.reply_text("\n\n".join(lines))


async def status_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    storage: Storage = context.application.bot_data["storage"]
    config: Config = context.application.bot_data["config"]

    paused = storage.is_paused()
    status_text = "⏸ Пауза" if paused else "✅ Активен"

    text = (
        f"Статус бота: {status_text}\n"
        f"Интервал сканирования: {config.scan_interval_seconds} секунд\n"
        f"Мин. объём: {config.min_volume}\n"
        f"Мин. ликвидность: {config.min_liquidity}\n"
        f"Cooldown алертов: {config.alert_cooldown_minutes} минут\n"
    )
    if update.message:
        await update.message.reply_text(text)


async def pause_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    storage: Storage = context.application.bot_data["storage"]
    storage.set_paused(True)
    if update.message:
        await update.message.reply_text("Уведомления приостановлены.", reply_markup=_main_keyboard())


async def resume_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    storage: Storage = context.application.bot_data["storage"]
    storage.set_paused(False)
    if update.message:
        await update.message.reply_text("Уведомления возобновлены.", reply_markup=_main_keyboard())


async def menu_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Обработка нажатий на русские кнопки и ввода числа порога без команд.
    """
    if not update.message or not update.message.text:
        return

    raw_text = update.message.text.strip()
    text = raw_text.lower()

    # Удобство: если просто прислали ссылку на Polymarket — покажем стакан
    if ("polymarket.com/event/" in text or "polymarket.com/market/" in text) and not raw_text.startswith("/"):
        context.args = [raw_text]
        await book_handler(update, context)
        return

    # Если ждём номер позиции для закрытия после inline‑кнопки
    if context.user_data.get("waiting_close_index") and update.effective_user:
        context.user_data.pop("waiting_close_index", None)
        num_text = text
        try:
            idx = int(num_text)
        except ValueError:
            await update.message.reply_text(
                "Нужно отправить только номер позиции, например 1. Сначала обнови список: /positions.",
                reply_markup=_main_keyboard(),
            )
            return
        context.args = [str(idx)]
        await close_position_handler(update, context)
        return

    # Обработка пунктов меню
    if "топ-10" in text or text.startswith("📈"):
        await markets_handler(update, context)
    elif "сохранённые ссылки" in text or "сохраненные ссылки" in text or raw_text.strip().startswith("🗂"):
        await saved_links_handler(update, context)
    elif "справка" in text or "помощь" in text or "help" in text or raw_text.strip().startswith("📖"):
        await help_handler(update, context)
    elif "добавить кошелёк" in text or "кошелек" in text or "кошелёк" in text:
        await update.message.reply_text(
            "Отправь адрес кошелька Polymarket в формате 0x....",
            reply_markup=_main_keyboard(),
        )
    elif text.startswith("👛") or "мои кошельки" in text:
        await wallets_handler(update, context)
    elif "открытые позиции" in text or "мои позиции" in text or text.startswith("📊"):
        await positions_handler(update, context)
    elif "история сделок" in text or "история ордеров" in text or text.startswith("📜"):
        await orders_history_handler(update, context)
    elif text.startswith("удалить "):
        wallet_storage: WalletStorage = context.application.bot_data["wallet_storage"]
        user_id = update.effective_user.id if update.effective_user else None
        if user_id is None:
            await update.message.reply_text("Не удалось определить ваш Telegram ID.")
            return
        addr = text.split(maxsplit=1)[1].strip()
        if not (addr.startswith("0x") and len(addr) == 42 and all(c in "0123456789abcdefABCDEF" for c in addr[2:])):
            await update.message.reply_text("Нужен валидный адрес в формате 0x + 40 hex-символов.")
            return
        removed = wallet_storage.remove_wallet(user_id=user_id, address=addr)
        if removed:
            await update.message.reply_text(f"Кошелёк {addr} удалён из отслеживания.", reply_markup=_main_keyboard())
        else:
            await update.message.reply_text(f"Кошелёк {addr} не найден в списке.", reply_markup=_main_keyboard())
    elif text.startswith("0x") and len(text) >= 10:
        # Пытаемся воспринять сообщение как адрес кошелька
        wallet_storage: WalletStorage = context.application.bot_data["wallet_storage"]
        user_id = update.effective_user.id if update.effective_user else None
        if user_id is None:
            await update.message.reply_text("Не удалось определить ваш Telegram ID.")
            return

        addr = text.strip()
        if not (addr.startswith("0x") and len(addr) == 42 and all(c in "0123456789abcdefABCDEF" for c in addr[2:])):
            await update.message.reply_text("Похоже, это невалидный адрес. Нужен формат 0x + 40 hex-символов.")
            return

        added = wallet_storage.add_wallet(user_id=user_id, address=addr)
        if added:
            await update.message.reply_text(f"Кошелёк {addr} добавлен в отслеживание.", reply_markup=_main_keyboard())
        else:
            await update.message.reply_text(f"Кошелёк {addr} уже есть в списке.", reply_markup=_main_keyboard())
    elif "пауза" in text or "продолжить" in text or "⏸" in raw_text or "▶" in raw_text:
        storage = context.application.bot_data["storage"]
        paused = storage.is_paused()
        if paused:
            storage.set_paused(False)
            await update.message.reply_text("Уведомления возобновлены.", reply_markup=_main_keyboard())
        else:
            storage.set_paused(True)
            await update.message.reply_text("Уведомления приостановлены. Нажмите кнопку снова для возобновления.", reply_markup=_main_keyboard())


def build_application(
    config: Config,
    storage: Storage,
    scanner: SpreadScanner,
) -> Application:
    """
    Build and configure the Telegram Application instance.
    """
    application = ApplicationBuilder().token(config.telegram_bot_token).build()

    # Bot-shared objects
    application.bot_data["config"] = config
    application.bot_data["storage"] = storage
    application.bot_data["scanner"] = scanner
    application.bot_data["chat_id"] = config.telegram_chat_id
    wallet_storage = WalletStorage()
    application.bot_data["wallet_storage"] = wallet_storage
    application.bot_data["wallet_tracker"] = WalletTracker(wallet_storage)

    # Commands
    application.add_handler(CommandHandler("start", start_handler))
    application.add_handler(CommandHandler("help", help_handler))
    application.add_handler(CommandHandler("setspread", setspread_handler))
    application.add_handler(CommandHandler("getspread", getspread_handler))
    application.add_handler(CommandHandler("markets", markets_handler))
    application.add_handler(CommandHandler("wallets", wallets_handler))
    application.add_handler(CommandHandler("setmywallet", setmywallet_handler))
    application.add_handler(CommandHandler("orders", orders_handler))
    application.add_handler(CommandHandler("close", close_position_handler))
    application.add_handler(CommandHandler("orders_history", orders_history_handler))
    application.add_handler(CommandHandler("positions", positions_handler))
    application.add_handler(CommandHandler("book", book_handler))
    application.add_handler(CommandHandler("saved_links", saved_links_handler))
    application.add_handler(CommandHandler("mywallet_notify", mywallet_notify_handler))
    application.add_handler(CommandHandler("notify_fills", notify_fills_handler))
    application.add_handler(CommandHandler("notify_orders", notify_orders_handler))
    application.add_handler(CommandHandler("notify_position", notify_position_handler))
    application.add_handler(CommandHandler("status", status_handler))
    application.add_handler(CommandHandler("top5", top5_spreads_handler))
    application.add_handler(CommandHandler("pause", pause_handler))
    application.add_handler(CommandHandler("resume", resume_handler))

    # Inline callbacks (кнопки под сообщениями)
    application.add_handler(CallbackQueryHandler(callback=close_position_callback, pattern="^close_position$"))
    application.add_handler(CallbackQueryHandler(callback=saved_link_callback, pattern="^saved_link:"))
    application.add_handler(CallbackQueryHandler(callback=book_outcome_callback, pattern="^book_outcome_idx:"))
    application.add_handler(CallbackQueryHandler(callback=event_market_callback, pattern="^event_market_idx:"))

    # Text-based menu (Russian buttons, plain text)
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, menu_text_handler))

    # Уведомления о спредах отключены — топ спредов только по кнопке «Топ-10 спредов»
    # application.job_queue.run_repeating(_scan_job, ...) — не запускаем
    # Опрос активности кошельков (раз в 60 сек)
    application.job_queue.run_repeating(
        _wallet_poll_job,
        interval=60,
        first=15,
        name="wallet_activity",
    )

    return application

