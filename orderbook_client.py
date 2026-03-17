from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse
from urllib.parse import parse_qs

import aiohttp

logger = logging.getLogger(__name__)

GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"

DEBUG_LOG_PATH = "debug-8a2b8c.log"
DEBUG_SESSION_ID = "8a2b8c"


def _dbg(hypothesis_id: str, location: str, message: str, data: Dict[str, Any]) -> None:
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


@dataclass
class BookLevel:
    price: float
    size: float


@dataclass
class OrderBookSide:
    levels: List[BookLevel]


@dataclass
class OrderBook:
    bids: OrderBookSide
    asks: OrderBookSide


@dataclass
class MarketTokens:
    title: str
    market_slug: str
    # Полный список исходов (outcome -> clob token id) для рынков с >2 вариантами
    outcomes: List[Tuple[str, str]]
    # Удобный фолбэк для бинарных рынков
    token_yes: Optional[str]
    token_no: Optional[str]


def _parse_json_maybe(s: Any) -> Any:
    if isinstance(s, str):
        ss = s.strip()
        if (ss.startswith("[") and ss.endswith("]")) or (ss.startswith("{") and ss.endswith("}")):
            try:
                return json.loads(ss)
            except Exception:
                return s
    return s


def extract_market_slug_from_polymarket_url(url: str) -> Optional[str]:
    """
    Backward-compatible helper: tries to return a market slug from a Polymarket URL.
    Prefer using extract_polymarket_ref for event-aware parsing.
    """
    try:
        p = urlparse(url.strip())
        path = (p.path or "").strip("/")
        parts = [x for x in path.split("/") if x]
        if len(parts) >= 2 and parts[0] == "market":
            return parts[1]
        if len(parts) >= 3 and parts[0] == "event":
            return parts[-1]
        return None
    except Exception:
        return None


def extract_polymarket_ref(url: str) -> Optional[Tuple[str, str]]:
    """
    Parse Polymarket URL into a reference tuple: ("market"|"event", slug).
    Also supports event URLs that already include a market slug via query parameters.
    """
    try:
        p = urlparse(url.strip())
        path = (p.path or "").strip("/")
        parts = [x for x in path.split("/") if x]

        # If the URL contains a market slug explicitly in query params, prefer it.
        q = parse_qs(p.query or "")
        for key in ("market", "market_slug", "marketSlug", "m", "slug"):
            if key in q and q[key]:
                cand = str(q[key][0]).strip()
                if cand:
                    return ("market", cand)

        if len(parts) >= 2 and parts[0] == "market":
            return ("market", parts[1])
        if len(parts) >= 2 and parts[0] == "event":
            # Common shapes:
            # - /event/<event_slug>
            # - /event/<category>/<event_slug>
            # - /event/<event_slug>/<market_slug>   (deep-link to a specific market within event)
            picked = parts[1] if len(parts) >= 3 else parts[-1]
            return ("event", picked)
        return None
    except Exception:
        return None


async def fetch_event_markets_by_slug(
    session: aiohttp.ClientSession,
    event_slug: str,
    *,
    limit: int = 40,
) -> Optional[List[MarketTokens]]:
    """
    Fetch markets nested under an event (multi-market event pages).
    Uses Gamma API endpoint: /events/slug/{slug}.
    """
    url = f"{GAMMA_BASE}/events/slug/{event_slug}"
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            status = resp.status
            if status != 200:
                body = await resp.text()
                _dbg(
                    "E",
                    "orderbook_client.py:fetch_event_markets_by_slug",
                    "Gamma /events/slug non-200",
                    {"status": status, "slug": event_slug, "bodyHead": body[:300]},
                )
                return None
            data = await resp.json()
    except Exception:
        logger.exception("Gamma event fetch failed for slug=%s", event_slug)
        _dbg(
            "E",
            "orderbook_client.py:fetch_event_markets_by_slug",
            "Gamma /events/slug exception",
            {"slug": event_slug},
        )
        return None

    if not isinstance(data, dict):
        return None
    markets = data.get("markets")
    if not isinstance(markets, list):
        return None

    out: List[MarketTokens] = []
    for m in markets[: max(1, limit)]:
        if not isinstance(m, dict):
            continue
        mslug = str(m.get("slug") or "").strip()
        if not mslug:
            continue
        title = str(m.get("question") or m.get("title") or m.get("name") or mslug)

        outcomes_raw = _parse_json_maybe(m.get("outcomes"))
        token_ids_raw = _parse_json_maybe(m.get("clobTokenIds"))

        outcomes: List[str] = []
        if isinstance(outcomes_raw, list):
            outcomes = [str(x) for x in outcomes_raw]

        token_ids: List[str] = []
        if isinstance(token_ids_raw, list):
            token_ids = [str(x) for x in token_ids_raw]

        outcome_pairs: List[Tuple[str, str]] = []
        if outcomes and len(outcomes) == len(token_ids):
            outcome_pairs = [(outcomes[i], token_ids[i]) for i in range(len(outcomes))]
        elif token_ids:
            outcome_pairs = [(f"OUTCOME #{i+1}", token_ids[i]) for i in range(len(token_ids))]

        token_yes = None
        token_no = None
        if outcomes and len(outcomes) == len(token_ids):
            for i, o in enumerate(outcomes):
                oo = o.strip().lower()
                if oo == "yes":
                    token_yes = token_ids[i]
                elif oo == "no":
                    token_no = token_ids[i]
        elif len(token_ids) >= 2:
            token_yes, token_no = token_ids[0], token_ids[1]

        out.append(
            MarketTokens(
                title=title,
                market_slug=mslug,
                outcomes=outcome_pairs,
                token_yes=token_yes,
                token_no=token_no,
            )
        )

    _dbg(
        "E",
        "orderbook_client.py:fetch_event_markets_by_slug",
        "Gamma event markets extracted",
        {"slug": event_slug, "marketsN": len(out)},
    )
    return out

async def fetch_market_tokens_by_slug(
    session: aiohttp.ClientSession,
    market_slug: str,
) -> Optional[MarketTokens]:
    """
    Ищет рынок в Gamma API по market slug и вытаскивает token_id из clobTokenIds.
    Поддерживает рынки с несколькими исходами (outcomes).
    """
    url = f"{GAMMA_BASE}/markets"
    params = {"slug": market_slug, "limit": "5"}
    try:
        async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            status = resp.status
            if status != 200:
                body = await resp.text()
                _dbg(
                    "B",
                    "orderbook_client.py:fetch_market_tokens_by_slug",
                    "Gamma /markets non-200",
                    {"status": status, "slug": market_slug, "bodyHead": body[:300]},
                )
                return None
            data = await resp.json()
    except Exception:
        logger.exception("Gamma fetch failed for slug=%s", market_slug)
        _dbg(
            "B",
            "orderbook_client.py:fetch_market_tokens_by_slug",
            "Gamma /markets exception",
            {"slug": market_slug},
        )
        return None

    markets = data if isinstance(data, list) else (data.get("data") if isinstance(data, dict) else None)
    if not isinstance(markets, list):
        _dbg(
            "B",
            "orderbook_client.py:fetch_market_tokens_by_slug",
            "Gamma response not list",
            {"slug": market_slug, "type": str(type(data))[:80]},
        )
        return None
    m = None
    for item in markets:
        if isinstance(item, dict) and str(item.get("slug") or "") == market_slug:
            m = item
            break
    if not isinstance(m, dict):
        _dbg(
            "B",
            "orderbook_client.py:fetch_market_tokens_by_slug",
            "Gamma no exact slug match in result",
            {"slug": market_slug, "returnedCount": len(markets)},
        )
        return None

    title = str(m.get("question") or m.get("title") or m.get("name") or market_slug)
    outcomes_raw = _parse_json_maybe(m.get("outcomes"))
    token_ids_raw = _parse_json_maybe(m.get("clobTokenIds"))

    outcomes: List[str] = []
    if isinstance(outcomes_raw, list):
        outcomes = [str(x) for x in outcomes_raw]

    token_ids: List[str] = []
    if isinstance(token_ids_raw, list):
        token_ids = [str(x) for x in token_ids_raw]

    outcome_pairs: List[Tuple[str, str]] = []
    if outcomes and len(outcomes) == len(token_ids):
        outcome_pairs = [(outcomes[i], token_ids[i]) for i in range(len(outcomes))]
    elif token_ids:
        # Если outcomes нет, но токены есть — создадим placeholder имена
        outcome_pairs = [(f"OUTCOME #{i+1}", token_ids[i]) for i in range(len(token_ids))]

    token_yes = None
    token_no = None
    if len(outcomes) == len(token_ids) and outcomes:
        for i, o in enumerate(outcomes):
            oo = o.strip().lower()
            if oo == "yes":
                token_yes = token_ids[i]
            elif oo == "no":
                token_no = token_ids[i]
    elif len(token_ids) >= 2:
        # Фолбэк: предположим порядок YES/NO
        token_yes, token_no = token_ids[0], token_ids[1]

    _dbg(
        "B",
        "orderbook_client.py:fetch_market_tokens_by_slug",
        "Gamma tokens extracted",
        {
            "slug": market_slug,
            "titleHead": title[:120],
            "outcomesN": len(outcomes),
            "tokenIdsN": len(token_ids),
            "hasYes": bool(token_yes),
            "hasNo": bool(token_no),
        },
    )

    return MarketTokens(
        title=title,
        market_slug=market_slug,
        outcomes=outcome_pairs,
        token_yes=token_yes,
        token_no=token_no,
    )


def _parse_levels(raw_levels: Any) -> List[BookLevel]:
    out: List[BookLevel] = []
    if not isinstance(raw_levels, list):
        return out
    for lvl in raw_levels:
        if isinstance(lvl, dict):
            price = lvl.get("price")
            size = lvl.get("size")
        elif isinstance(lvl, (list, tuple)) and len(lvl) >= 2:
            price, size = lvl[0], lvl[1]
        else:
            continue
        try:
            out.append(BookLevel(price=float(price), size=float(size)))
        except Exception:
            continue
    return out


async def fetch_orderbook(
    session: aiohttp.ClientSession,
    token_id: str,
) -> Optional[OrderBook]:
    url = f"{CLOB_BASE}/book"
    params = {"token_id": token_id}
    try:
        async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                body = await resp.text()
                _dbg(
                    "C",
                    "orderbook_client.py:fetch_orderbook",
                    "CLOB /book non-200",
                    {"status": resp.status, "tokenHead": token_id[:12], "bodyHead": body[:300]},
                )
                logger.warning("CLOB /book status=%s for token=%s", resp.status, token_id[:12])
                return None
            data = await resp.json()
    except Exception:
        logger.exception("CLOB book fetch failed for token=%s", token_id[:12])
        _dbg(
            "D",
            "orderbook_client.py:fetch_orderbook",
            "CLOB /book exception",
            {"tokenHead": token_id[:12]},
        )
        return None

    if not isinstance(data, dict):
        _dbg(
            "C",
            "orderbook_client.py:fetch_orderbook",
            "CLOB /book response not dict",
            {"tokenHead": token_id[:12], "type": str(type(data))[:80]},
        )
        return None
    bids = _parse_levels(data.get("bids"))
    asks = _parse_levels(data.get("asks"))
    _dbg(
        "C",
        "orderbook_client.py:fetch_orderbook",
        "CLOB /book ok",
        {"tokenHead": token_id[:12], "bidsN": len(bids), "asksN": len(asks)},
    )
    return OrderBook(bids=OrderBookSide(bids), asks=OrderBookSide(asks))


def summarize_top_levels(book: OrderBook, n: int = 5) -> Tuple[List[BookLevel], List[BookLevel], Optional[float], Optional[float], Optional[int]]:
    # В API порядок уровней может отличаться; нормализуем:
    # - bids: по цене убыванию (лучший bid самый высокий)
    # - asks: по цене возрастанию (лучший ask самый низкий)
    bids_sorted = sorted(book.bids.levels, key=lambda lv: lv.price, reverse=True)
    asks_sorted = sorted(book.asks.levels, key=lambda lv: lv.price)
    bids = bids_sorted[:n]
    asks = asks_sorted[:n]
    best_bid = bids[0].price if bids else None
    best_ask = asks[0].price if asks else None
    spread_cents = None
    if best_bid is not None and best_ask is not None and best_ask >= best_bid:
        spread_cents = int(round((best_ask - best_bid) * 100))
    return bids, asks, best_bid, best_ask, spread_cents

