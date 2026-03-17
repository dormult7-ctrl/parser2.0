"""
Трекер активности кошельков Polymarket через Data API.
Activity: GET /activity?user=<address>
Positions: GET /positions?user=<address>
Closed: GET /closed-positions?user=<address>
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List, Optional, Tuple

import aiohttp

from wallet_storage import WalletStorage

logger = logging.getLogger(__name__)

DATA_API_BASE = "https://data-api.polymarket.com"

# Заголовки для Data API (некоторые API требуют User-Agent)
DATA_API_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "PolymarketBot/1.0 (Telegram)",
}


@dataclass
class UserPosition:
    """Позиция пользователя по рынку."""
    condition_id: Optional[str] = None
    title: str = ""
    slug: Optional[str] = None
    event_slug: Optional[str] = None
    outcome: str = ""  # YES / NO
    size: float = 0.0
    avg_price: float = 0.0
    current_value: float = 0.0
    cur_price: Optional[float] = None
    cash_pnl: Optional[float] = None
    percent_pnl: Optional[float] = None
    redeemable: bool = False
    end_date: Optional[str] = None  # ISO, для фильтра «рынок ещё не закрыт»


@dataclass
class ClosedPosition:
    """Закрытая позиция (для истории с профитом)."""
    title: str = ""
    outcome: str = ""
    avg_price: float = 0.0
    total_bought: float = 0.0
    realized_pnl: Optional[float] = None
    percent_realized_pnl: Optional[float] = None
    timestamp: Optional[int] = None
    end_date: Optional[str] = None


@dataclass
class WalletActivity:
    """Одно событие активности кошелька (сделка и т.д.)."""
    wallet: str
    event_id: str  # transactionHash или id для дедупликации
    timestamp: int  # unix
    activity_type: str  # TRADE, REDEEM, MERGE, SPLIT, REWARD, CONVERSION
    side: Optional[str]  # BUY, SELL
    outcome: Optional[str]  # YES, NO
    market_title: str
    price: Optional[float]
    size: Optional[float]
    usdc_size: Optional[float]
    event_slug: Optional[str]
    slug: Optional[str]
    condition_id: Optional[str]


def _parse_activity(wallet: str, raw: dict) -> Optional[WalletActivity]:
    """Парсит один элемент из ответа /activity в WalletActivity."""
    try:
        event_id = str(raw.get("transactionHash") or raw.get("id") or "")
        if not event_id:
            return None
        ts = raw.get("timestamp")
        if ts is None:
            return None
        try:
            timestamp = int(ts)
        except (TypeError, ValueError):
            return None
        activity_type = str(raw.get("type") or "TRADE")
        side = raw.get("side")
        if side is not None:
            side = str(side).upper()
        outcome = raw.get("outcome")
        if outcome is not None:
            outcome = str(outcome).upper()
        market_title = str(raw.get("title") or raw.get("name") or raw.get("question") or "—")
        price = raw.get("price")
        if price is not None:
            try:
                price = float(price)
            except (TypeError, ValueError):
                price = None
        size = raw.get("size")
        if size is not None:
            try:
                size = float(size)
            except (TypeError, ValueError):
                size = None
        usdc_size = raw.get("usdcSize")
        if usdc_size is not None:
            try:
                usdc_size = float(usdc_size)
            except (TypeError, ValueError):
                usdc_size = None
        event_slug = raw.get("eventSlug")
        slug = raw.get("slug")
        condition_id = raw.get("conditionId")
        return WalletActivity(
            wallet=wallet,
            event_id=event_id,
            timestamp=timestamp,
            activity_type=activity_type,
            side=side,
            outcome=outcome,
            market_title=market_title,
            price=price,
            size=size,
            usdc_size=usdc_size,
            event_slug=event_slug,
            slug=slug,
            condition_id=condition_id,
        )
    except Exception:
        logger.debug("Skip malformed activity item: %s", raw)
        return None


async def fetch_activity_for_wallet(
    session: aiohttp.ClientSession,
    address: str,
    since_ts: int,
    limit: int = 100,
) -> List[WalletActivity]:
    """
    Запрашивает активность по кошельку с data-api.polymarket.com/activity.
    Возвращает только события с timestamp > since_ts, отсортированные по времени (новые первые).
    """
    url = f"{DATA_API_BASE}/activity"
    params = {
        "user": address,
        "limit": str(limit),
        "sortBy": "TIMESTAMP",
        "sortDirection": "DESC",
    }
    if since_ts > 0:
        params["start"] = str(since_ts)
    try:
        async with session.get(
            url,
            params=params,
            timeout=aiohttp.ClientTimeout(total=20),
            headers=DATA_API_HEADERS,
        ) as resp:
            resp.raise_for_status()
            data = await resp.json()
    except Exception:
        logger.exception("Failed to fetch activity for %s", address[:18] + "...")
        return []
    items = data if isinstance(data, list) else (data.get("data") or data.get("activities") or [])
    if not isinstance(items, list):
        return []
    out: List[WalletActivity] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        ev = _parse_activity(address, item)
        if ev is None:
            continue
        if since_ts > 0 and ev.timestamp <= since_ts:
            continue
        out.append(ev)
    return out


async def _request_positions(
    session: aiohttp.ClientSession,
    url: str,
    params: dict,
) -> Optional[List[UserPosition]]:
    """Один запрос к /positions; возвращает список или None при ошибке."""
    try:
        async with session.get(
            url,
            params=params,
            timeout=aiohttp.ClientTimeout(total=25),
            headers=DATA_API_HEADERS,
        ) as resp:
            body = await resp.text()
            if resp.status != 200:
                logger.warning("Positions API %s: %s", resp.status, body[:300])
                return None
            try:
                data = json.loads(body) if body else None
            except json.JSONDecodeError:
                data = None
            if data is None:
                return []
            items = data if isinstance(data, list) else (data.get("data") if isinstance(data, dict) else None) or []
            if not isinstance(items, list):
                return []
            out: List[UserPosition] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                try:
                    size = float(item.get("size") or 0)
                    avg_price = float(item.get("avgPrice") or 0)
                    current_value = float(item.get("currentValue") or 0)
                    cur_price = item.get("curPrice")
                    cur_price = float(cur_price) if cur_price is not None else None
                    cash_pnl = item.get("cashPnl")
                    cash_pnl = float(cash_pnl) if cash_pnl is not None else None
                    percent_pnl = item.get("percentPnl")
                    percent_pnl = float(percent_pnl) if percent_pnl is not None else None
                    out.append(
                        UserPosition(
                            condition_id=item.get("conditionId"),
                            title=str(item.get("title") or "—"),
                            slug=item.get("slug"),
                            event_slug=item.get("eventSlug"),
                            outcome=str(item.get("outcome") or "").upper(),
                            size=size,
                            avg_price=avg_price,
                            current_value=current_value,
                            cur_price=cur_price,
                            cash_pnl=cash_pnl,
                            percent_pnl=percent_pnl,
                            redeemable=bool(item.get("redeemable")),
                            end_date=item.get("endDate"),
                        )
                    )
                except (TypeError, ValueError):
                    logger.debug("Skip malformed position item: %s", item)
                    continue
            return out
    except asyncio.TimeoutError:
        logger.warning("Positions API timeout")
        return None
    except Exception:
        logger.exception("Positions API request failed")
        return None


async def fetch_positions(
    session: aiohttp.ClientSession,
    address: str,
    limit: int = 100,
) -> List[UserPosition]:
    """
    Запрашивает текущие позиции по кошельку: GET /positions?user=...
    С повтором при сбое и заголовками для совместимости с API.
    """
    url = f"{DATA_API_BASE}/positions"
    addr = (address.strip() or "").lower()
    if not addr.startswith("0x"):
        addr = f"0x{addr}"
    params = {
        "user": addr,
        "limit": str(min(limit, 500)),
        "sortBy": "TOKENS",
        "sortDirection": "DESC",
        "sizeThreshold": "0",
    }
    result = await _request_positions(session, url, params)
    if result is not None:
        return result
    await asyncio.sleep(2)
    result = await _request_positions(session, url, params)
    if result is not None:
        return result
    logger.warning("Positions API failed after retry for %s", addr[:18])
    return []


def _parse_end_date_utc(s: Optional[str]) -> Optional[datetime]:
    """Парсит ISO дату окончания рынка (Z или +00:00). Возвращает None если не удалось."""
    if not s or not isinstance(s, str):
        return None
    s = s.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


def filter_active_positions(positions: List[UserPosition]) -> List[UserPosition]:
    """Оставляет только позиции по рынкам, которые ещё не закрылись (end_date в будущем)."""
    if not positions:
        return []
    now = datetime.now(timezone.utc)
    out: List[UserPosition] = []
    for p in positions:
        try:
            end_dt = _parse_end_date_utc(p.end_date)
            if end_dt is None:
                out.append(p)
                continue
            if end_dt > now:
                out.append(p)
        except Exception:
            logger.debug("Skip position with bad end_date: %s", getattr(p, "end_date", None))
            out.append(p)
    return out


async def fetch_closed_positions(
    session: aiohttp.ClientSession,
    address: str,
    limit: int = 30,
) -> List[ClosedPosition]:
    """Закрытые позиции с реализованным PnL для истории сделок."""
    url = f"{DATA_API_BASE}/closed-positions"
    addr = address if address.startswith("0x") else f"0x{address}"
    params = {"user": addr, "limit": str(limit), "sortBy": "TIMESTAMP", "sortDirection": "DESC"}
    try:
        async with session.get(
            url,
            params=params,
            timeout=aiohttp.ClientTimeout(total=25),
            headers=DATA_API_HEADERS,
        ) as resp:
            if resp.status != 200:
                logger.warning("Closed positions API %s for %s", resp.status, addr[:18])
                return []
            data = await resp.json()
    except asyncio.TimeoutError:
        logger.warning("Timeout fetching closed positions for %s", addr[:18])
        return []
    except Exception:
        logger.exception("Failed to fetch closed positions for %s", addr[:18] + "...")
        return []
    if data is None:
        return []
    items = data if isinstance(data, list) else (data.get("data") if isinstance(data, dict) else []) or []
    if not isinstance(items, list):
        return []
    out: List[ClosedPosition] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            realized = item.get("realizedPnl")
            realized = float(realized) if realized is not None else None
            pct = item.get("percentRealizedPnl")
            pct = float(pct) if pct is not None else None
            ts = item.get("timestamp")
            if ts is not None:
                try:
                    ts = int(ts)
                except (TypeError, ValueError):
                    ts = None
            out.append(
                ClosedPosition(
                    title=str(item.get("title") or "—"),
                    outcome=str(item.get("outcome") or "").upper(),
                    avg_price=float(item.get("avgPrice") or 0),
                    total_bought=float(item.get("totalBought") or 0),
                    realized_pnl=realized,
                    percent_realized_pnl=pct,
                    timestamp=ts,
                    end_date=item.get("endDate"),
                )
            )
        except (TypeError, ValueError):
            logger.debug("Skip malformed closed position: %s", item)
            continue
    return out


async def fetch_activity_history(
    session: aiohttp.ClientSession,
    address: str,
    limit: int = 30,
) -> List[WalletActivity]:
    """Последние события активности (для /orders_history)."""
    return await fetch_activity_for_wallet(session, address, since_ts=0, limit=limit)


class WalletTracker:
    """
    Опрашивает Data API по всем отслеживаемым кошелькам,
    обновляет last_ts, возвращает список новых активностей для уведомлений.
    """

    def __init__(self, wallet_storage: WalletStorage) -> None:
        self._storage = wallet_storage
        self._session: Optional[aiohttp.ClientSession] = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def poll_all(self) -> List[Tuple[int, WalletActivity]]:
        """
        Для каждого отслеживаемого кошелька запрашивает новую активность,
        обновляет last_ts, возвращает список (telegram_user_id, WalletActivity)
        для отправки уведомлений. Каждое событие возвращается один раз.
        """
        session = await self._get_session()
        pairs = self._storage.get_all_tracked_wallets_with_users()
        notifications: List[Tuple[int, WalletActivity]] = []
        for user_id, address in pairs:
            since_ts = self._storage.get_last_activity_ts(address)
            activities = await fetch_activity_for_wallet(session, address, since_ts)
            if not activities:
                continue
            # Сортируем по времени по возрастанию и обновляем last_ts максимальным
            activities.sort(key=lambda a: a.timestamp)
            max_ts = since_ts
            for ev in activities:
                # Важно двигать last_ts даже для уже обработанных event_id,
                # иначе будем постоянно заново запрашивать один и тот же диапазон.
                if ev.timestamp > max_ts:
                    max_ts = ev.timestamp
                if self._storage.is_event_processed(address, ev.event_id):
                    continue
                notifications.append((user_id, ev))
            self._storage.set_last_activity_ts(address, max_ts)
        return notifications
