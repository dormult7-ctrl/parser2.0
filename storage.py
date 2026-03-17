from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass
class StorageState:
    threshold_cents: int
    paused: bool
    last_alert_timestamps: Dict[str, str] = field(default_factory=dict)
    # ISO 8601 UTC strings
    saved_links: Dict[int, List[str]] = field(default_factory=dict)


class Storage:
    """
    Simple JSON-based storage for bot state.

    - current spread threshold (in cents)
    - paused/resumed state
    - last alert timestamps per market_id
    """

    def __init__(self, path: str, default_threshold_cents: int) -> None:
        self._path = Path(path)
        self._lock = Lock()
        self._state = self._load_or_init(default_threshold_cents)

    def _load_or_init(self, default_threshold_cents: int) -> StorageState:
        if not self._path.exists():
            logger.info("Storage file does not exist, initializing new state: %s", self._path)
            return StorageState(
                threshold_cents=default_threshold_cents,
                paused=False,
                last_alert_timestamps={},
                saved_links={},
            )

        try:
            raw = self._path.read_text(encoding="utf-8")
            data = json.loads(raw)
            raw_saved = data.get("saved_links", {}) if isinstance(data, dict) else {}
            saved_links: Dict[int, List[str]] = {}
            if isinstance(raw_saved, dict):
                for uid, items in raw_saved.items():
                    try:
                        key = int(uid)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(items, list):
                        saved_links[key] = [str(x) for x in items if x]
            return StorageState(
                threshold_cents=int(data.get("threshold_cents", default_threshold_cents)),
                paused=bool(data.get("paused", False)),
                last_alert_timestamps=dict(data.get("last_alert_timestamps", {})),
                saved_links=saved_links,
            )
        except Exception:
            logger.exception("Failed to load storage file, reinitializing: %s", self._path)
            return StorageState(
                threshold_cents=default_threshold_cents,
                paused=False,
                last_alert_timestamps={},
                saved_links={},
            )

    def _persist(self) -> None:
        try:
            payload = {
                "threshold_cents": self._state.threshold_cents,
                "paused": self._state.paused,
                "last_alert_timestamps": self._state.last_alert_timestamps,
                "saved_links": self._state.saved_links,
            }
            tmp_path = self._path.with_suffix(self._path.suffix + ".tmp")
            tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp_path.replace(self._path)
        except Exception:
            logger.exception("Failed to persist storage state to %s", self._path)

    # Threshold

    def get_threshold_cents(self) -> int:
        with self._lock:
            return self._state.threshold_cents

    def set_threshold_cents(self, value: int) -> None:
        if value <= 0:
            raise ValueError("Threshold must be positive (in cents)")
        with self._lock:
            self._state.threshold_cents = value
            self._persist()

    # Paused

    def is_paused(self) -> bool:
        with self._lock:
            return self._state.paused

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._state.paused = paused
            self._persist()

    # Alert timestamps

    def get_last_alert_time(self, market_id: str) -> Optional[datetime]:
        with self._lock:
            ts = self._state.last_alert_timestamps.get(market_id)
        if not ts:
            return None
        try:
            return datetime.fromisoformat(ts)
        except ValueError:
            logger.warning("Invalid timestamp in storage for market %s: %s", market_id, ts)
            return None

    def set_last_alert_time(self, market_id: str, when: datetime) -> None:
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        with self._lock:
            self._state.last_alert_timestamps[market_id] = when.isoformat()
            self._persist()

    # Saved links (per user)

    def add_saved_link(self, user_id: int, url: str, max_items: int = 50) -> None:
        """Сохраняет ссылку (обычно Polymarket) в истории пользователя."""
        u = (url or "").strip()
        if not u:
            return
        with self._lock:
            lst = self._state.saved_links.setdefault(int(user_id), [])
            # Убираем дубликат, чтобы он всплыл наверх
            lst = [x for x in lst if x != u]
            lst.insert(0, u)
            self._state.saved_links[int(user_id)] = lst[: max(1, int(max_items))]
            self._persist()

    def list_saved_links(self, user_id: int, limit: int = 10) -> List[str]:
        with self._lock:
            lst = list(self._state.saved_links.get(int(user_id), []))
        if limit <= 0:
            return lst
        return lst[:limit]

    def clear_saved_links(self, user_id: int) -> None:
        with self._lock:
            self._state.saved_links.pop(int(user_id), None)
            self._persist()

