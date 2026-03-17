from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv


@dataclass
class Config:
    telegram_bot_token: str
    telegram_chat_id: int

    scan_interval_seconds: int
    spread_threshold_cents: int
    min_volume: float
    min_liquidity: float
    alert_cooldown_minutes: int

    storage_path: str
    polymarket_base_url: str

    @classmethod
    def from_env(cls) -> "Config":
        """
        Load configuration from environment variables (with sane defaults where possible).
        """
        load_dotenv()

        token = os.getenv("TELEGRAM_BOT_TOKEN")
        chat_id_raw = os.getenv("TELEGRAM_CHAT_ID")

        if not token:
            raise ValueError("TELEGRAM_BOT_TOKEN is not set in environment")
        if not chat_id_raw:
            raise ValueError("TELEGRAM_CHAT_ID is not set in environment")

        try:
            chat_id = int(chat_id_raw)
        except ValueError as exc:
            raise ValueError("TELEGRAM_CHAT_ID must be an integer") from exc

        def _int(name: str, default: int) -> int:
            raw = os.getenv(name)
            if raw is None:
                return default
            try:
                return int(raw)
            except ValueError as exc:
                raise ValueError(f"{name} must be an integer") from exc

        def _float(name: str, default: float) -> float:
            raw = os.getenv(name)
            if raw is None:
                return default
            try:
                return float(raw)
            except ValueError as exc:
                raise ValueError(f"{name} must be a float") from exc

        scan_interval_seconds = _int("SCAN_INTERVAL_SECONDS", 30)
        spread_threshold_cents = _int("SPREAD_THRESHOLD_CENTS", 5)
        min_volume = _float("MIN_VOLUME", 100.0)
        # По умолчанию фильтр ликвидности выключен (0) — чтобы не отсеивать рынки.
        min_liquidity = _float("MIN_LIQUIDITY", 0.0)
        alert_cooldown_minutes = _int("ALERT_COOLDOWN_MINUTES", 30)

        storage_path = os.getenv("STORAGE_PATH", "state.json")

        # NOTE: This is a *likely* base URL for Polymarket CLOB API.
        # You MUST verify it against current Polymarket docs.
        polymarket_base_url = os.getenv(
            "POLYMARKET_BASE_URL",
            "https://clob.polymarket.com",
        )

        return cls(
            telegram_bot_token=token,
            telegram_chat_id=chat_id,
            scan_interval_seconds=scan_interval_seconds,
            spread_threshold_cents=spread_threshold_cents,
            min_volume=min_volume,
            min_liquidity=min_liquidity,
            alert_cooldown_minutes=alert_cooldown_minutes,
            storage_path=storage_path,
            polymarket_base_url=polymarket_base_url,
        )

