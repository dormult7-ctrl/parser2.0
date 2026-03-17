from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List

from config import Config
from polymarket_client import MarketQuote, PolymarketClient
from storage import Storage

logger = logging.getLogger(__name__)


@dataclass
class SpreadAlert:
    market_id: str
    market_name: str
    bid: float
    ask: float
    spread_cents: int
    threshold_cents: int
    volume: float
    liquidity: float
    url: str | None


@dataclass
class SpreadInfo:
    market_id: str
    market_name: str
    bid: float | None
    ask: float | None
    spread_cents: int | None
    volume: float | None
    liquidity: float | None
    url: str | None


class SpreadScanner:
    """
    Encapsulates logic for:
    - computing spreads
    - filtering by thresholds and cooldowns
    """

    def __init__(
        self,
        config: Config,
        storage: Storage,
        client: PolymarketClient,
    ) -> None:
        self._config = config
        self._storage = storage
        self._client = client

    async def _fetch_spreads_raw(self) -> List[SpreadInfo]:
        markets: list[MarketQuote] = await self._client.fetch_active_markets_with_quotes()
        infos: list[SpreadInfo] = []

        for m in markets:
            bid = m.best_bid
            ask = m.best_ask

            spread_cents: int | None
            if bid is not None and ask is not None and ask >= bid:
                spread_cents = int(round((ask - bid) * 100))
            else:
                spread_cents = None

            infos.append(
                SpreadInfo(
                    market_id=m.id,
                    market_name=m.name,
                    bid=bid,
                    ask=ask,
                    spread_cents=spread_cents,
                    volume=m.volume,
                    liquidity=m.liquidity,
                    url=m.url,
                )
            )

        return infos

    async def get_top_spreads(self, limit: int = 10) -> List[SpreadInfo]:
        """
        Топ рынков по спреду (по всему рынку), без учёта порога.
        Можно оставить минимальные фильтры по объёму/ликвидности.
        """
        infos = await self._fetch_spreads_raw()

        filtered: list[SpreadInfo] = []
        for info in infos:
            if info.spread_cents is None:
                continue
            # Показываем только "смысловые" спреды: > 5 центов
            if info.spread_cents <= 5:
                continue
            # Фильтры по объёму / ликвидности можно ослабить через конфиг
            if self._config.min_volume > 0 and info.volume is not None and info.volume < self._config.min_volume:
                continue
            if (
                self._config.min_liquidity > 0
                and info.liquidity is not None
                and info.liquidity < self._config.min_liquidity
            ):
                continue
            filtered.append(info)

        filtered.sort(key=lambda i: i.spread_cents or 0, reverse=True)
        return filtered[:limit]

    async def scan_for_alerts(self) -> List[SpreadAlert]:
        """
        Return list of SpreadAlert that should be sent *now*.

        Applies:
        - paused state
        - spread threshold
        - min volume / liquidity
        - cooldown per market
        """

        if self._storage.is_paused():
            logger.info("Scanner is paused; skipping alert scan")
            return []

        threshold_cents = self._storage.get_threshold_cents()
        cooldown = timedelta(minutes=self._config.alert_cooldown_minutes)
        now = datetime.now(timezone.utc)

        infos = await self._fetch_spreads_raw()
        alerts: list[SpreadAlert] = []

        for info in infos:
            if (
                info.spread_cents is None
                or info.bid is None
                or info.ask is None
            ):
                continue

            if info.spread_cents < threshold_cents:
                continue

            if self._config.min_volume > 0 and (info.volume is None or info.volume < self._config.min_volume):
                continue

            if self._config.min_liquidity > 0 and (info.liquidity is None or info.liquidity < self._config.min_liquidity):
                continue

            last_alert = self._storage.get_last_alert_time(info.market_id)
            if last_alert is not None and (now - last_alert) < cooldown:
                # Cooldown active, skip
                continue

            alert = SpreadAlert(
                market_id=info.market_id,
                market_name=info.market_name,
                bid=info.bid,
                ask=info.ask,
                spread_cents=info.spread_cents,
                threshold_cents=threshold_cents,
                volume=info.volume,
                liquidity=info.liquidity,
                url=info.url,
            )
            alerts.append(alert)

            # Update last alert time for this market
            self._storage.set_last_alert_time(info.market_id, now)

        return alerts

