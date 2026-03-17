from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import List, Optional

import aiohttp

logger = logging.getLogger(__name__)


@dataclass
class MarketQuote:
    id: str
    name: str
    best_bid: Optional[float]
    best_ask: Optional[float]
    volume: Optional[float]
    liquidity: Optional[float]
    url: Optional[str]


class PolymarketClient:
    """
    Thin abstraction over Polymarket public API.

    IMPORTANT:
        Polymarket HTTP/WebSocket APIs evolve over time.
        The example implementation below is INTENTIONALLY conservative
        and may require adjustment of:
          - base URL
          - path
          - query params
          - response field names

        ALWAYS verify against the latest official Polymarket docs
        BEFORE using in production.
    """

    def __init__(self, base_url: str) -> None:
        # base_url is expected to be Gamma API base URL.
        self._gamma_base_url = base_url.rstrip("/")
        self._session: Optional[aiohttp.ClientSession] = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def fetch_active_markets_with_quotes(self, limit: int = 100) -> List[MarketQuote]:
        """
        Fetch active markets with best bid/ask and basic liquidity data.

        RETURNS:
            List[MarketQuote] — fields may be None if missing in API response.

        TODO:
            - Double-check endpoint path and response schema.
            - Map actual fields from Polymarket to MarketQuote.
        """
        session = await self._get_session()

        # Use Gamma Markets API for discovery:
        #   https://gamma-api.polymarket.com/markets
        # It returns metadata including clobTokenIds, volume, liquidity, slug, etc.
        url = f"{self._gamma_base_url}/markets"

        params = {
            "limit": str(limit),
            "active": "true",
            "closed": "false",
        }

        try:
            async with session.get(url, params=params, timeout=10) as resp:
                resp.raise_for_status()
                data = await resp.json()
        except Exception:
            logger.exception("Failed to fetch markets from Polymarket")
            return []

        # Gamma /markets returns either:
        # - a list of markets, or
        # - an object with "data": [ ...markets... ]
        if isinstance(data, list):
            raw_markets = data
        elif isinstance(data, dict) and isinstance(data.get("data"), list):
            raw_markets = data["data"]
        else:
            logger.warning("Unexpected Gamma markets response: %s", str(data)[:400])
            return []

        markets: List[MarketQuote] = []

        for m in raw_markets:
            if not isinstance(m, dict):
                logger.debug("Skipping non-dict market entry: %r", m)
                continue

            market_id = str(m.get("id") or m.get("questionID") or m.get("slug") or "")
            if not market_id:
                continue

            name = str(m.get("question") or m.get("title") or m.get("name") or market_id)

            # Gamma provides bestBid / bestAsk directly for the market (CLOB aggregated).
            best_bid_raw = m.get("bestBid")
            best_ask_raw = m.get("bestAsk")

            try:
                best_bid = float(best_bid_raw) if best_bid_raw is not None else None
            except (TypeError, ValueError):
                best_bid = None

            try:
                best_ask = float(best_ask_raw) if best_ask_raw is not None else None
            except (TypeError, ValueError):
                best_ask = None

            # Use numeric fields for volume / liquidity if available
            volume = (
                m.get("volumeNum")
                or m.get("volume24hr")
                or m.get("volume24hrClob")
                or m.get("volume")
            )
            liquidity = (
                m.get("liquidityNum")
                or m.get("liquidityClob")
                or m.get("liquidity")
            )

            # Build a frontend URL that opens the specific contract.
            # Prefer /event/{eventSlug}/{marketSlug}, fall back to /market/{marketSlug}.
            market_slug = m.get("slug")
            market_url: Optional[str]

            if isinstance(market_slug, str) and market_slug:
                cleaned_market_slug = market_slug.strip().rstrip(".")

                # Try to use parent event slug if present
                events = m.get("events") or []
                event_slug: Optional[str] = None
                if isinstance(events, list) and events:
                    first_event = events[0]
                    if isinstance(first_event, dict):
                        raw_event_slug = first_event.get("slug")
                        if isinstance(raw_event_slug, str) and raw_event_slug:
                            event_slug = raw_event_slug.strip().rstrip(".")

                if event_slug:
                    market_url = f"https://polymarket.com/event/{event_slug}/{cleaned_market_slug}"
                else:
                    market_url = f"https://polymarket.com/market/{cleaned_market_slug}"
            else:
                market_url = None

            markets.append(
                MarketQuote(
                    id=market_id,
                    name=name,
                    best_bid=best_bid,
                    best_ask=best_ask,
                    volume=float(volume) if volume is not None else None,
                    liquidity=float(liquidity) if liquidity is not None else None,
                    url=market_url,
                )
            )

        return markets

