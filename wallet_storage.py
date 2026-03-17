from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

# Максимум хранимых event_id на кошелёк для дедупликации
MAX_PROCESSED_EVENT_IDS = 500

# Ключи настроек уведомлений для "моего" кошелька
PREF_NOTIFY_FILLS = "notify_fills"  # исполнение ордеров
PREF_NOTIFY_NEW_ORDERS = "notify_new_orders"  # новые ордера (если API отдаёт)
PREF_NOTIFY_POSITION_CLOSE = "notify_position_close"  # закрытие позиции
DEFAULT_MY_WALLET_PREFS = {
    PREF_NOTIFY_FILLS: True,
    PREF_NOTIFY_NEW_ORDERS: True,
    PREF_NOTIFY_POSITION_CLOSE: True,
}


@dataclass
class WalletState:
    # user_id -> list of wallet addresses (lowercased)
    user_wallets: Dict[int, List[str]] = field(default_factory=dict)
    # wallet address (lowercase) -> last processed activity timestamp (unix seconds)
    wallet_last_ts: Dict[str, int] = field(default_factory=dict)
    # user_id -> "my" wallet address (lowercased), один на пользователя
    user_my_wallet: Dict[int, str] = field(default_factory=dict)
    # user_id -> dict of notification preferences for my wallet
    my_wallet_prefs: Dict[int, Dict[str, bool]] = field(default_factory=dict)
    # wallet (lowercase) -> list of last N processed event_ids for dedup
    wallet_processed_events: Dict[str, List[str]] = field(default_factory=dict)


class WalletStorage:
    """
    Простое JSON-хранилище для отслеживаемых кошельков Polymarket.

    Хранит соответствие telegram user_id -> список адресов кошельков.
    """

    def __init__(self, path: str = "wallets.json") -> None:
        self._path = Path(path)
        self._lock = Lock()
        self._state = self._load_or_init()

    def _load_or_init(self) -> WalletState:
        if not self._path.exists():
            logger.info("Wallet storage file does not exist, initializing: %s", self._path)
            return WalletState()

        try:
            raw = self._path.read_text(encoding="utf-8")
            data = json.loads(raw)
            user_wallets = {
                int(uid): [addr.lower() for addr in addrs]
                for uid, addrs in data.get("user_wallets", {}).items()
            }
            wallet_last_ts = dict(data.get("wallet_last_ts", {}))
            user_my_wallet = {int(uid): addr.lower() for uid, addr in data.get("user_my_wallet", {}).items()}
            my_wallet_prefs = {}
            for uid, prefs in data.get("my_wallet_prefs", {}).items():
                my_wallet_prefs[int(uid)] = dict(prefs) if isinstance(prefs, dict) else {}
            wallet_processed_events = {
                k: list(v)[:MAX_PROCESSED_EVENT_IDS] if isinstance(v, list) else []
                for k, v in data.get("wallet_processed_events", {}).items()
            }
            return WalletState(
                user_wallets=user_wallets,
                wallet_last_ts=wallet_last_ts,
                user_my_wallet=user_my_wallet,
                my_wallet_prefs=my_wallet_prefs,
                wallet_processed_events=wallet_processed_events,
            )
        except Exception:
            logger.exception("Failed to load wallet storage, starting empty: %s", self._path)
            return WalletState()

    def _persist(self) -> None:
        try:
            payload = {
                "user_wallets": self._state.user_wallets,
                "wallet_last_ts": self._state.wallet_last_ts,
                "user_my_wallet": self._state.user_my_wallet,
                "my_wallet_prefs": self._state.my_wallet_prefs,
                "wallet_processed_events": self._state.wallet_processed_events,
            }
            tmp = self._path.with_suffix(self._path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(self._path)
        except Exception:
            logger.exception("Failed to persist wallet storage to %s", self._path)

    def list_wallets(self, user_id: int) -> List[str]:
        with self._lock:
            return list(self._state.user_wallets.get(user_id, []))

    def add_wallet(self, user_id: int, address: str) -> bool:
        """
        Добавляет кошелёк пользователю. Возвращает True, если добавили новый, False если уже был.
        """
        addr = address.lower()
        with self._lock:
            wallets = self._state.user_wallets.setdefault(user_id, [])
            if addr in wallets:
                return False
            wallets.append(addr)
            # Начинаем отслеживать с текущего момента, чтобы не слать старую историю
            self._state.wallet_last_ts[addr] = int(time.time())
            self._persist()
            return True

    def remove_wallet(self, user_id: int, address: str) -> bool:
        """
        Удаляет кошелёк пользователя. Возвращает True, если что-то удалили.
        """
        addr = address.lower()
        with self._lock:
            wallets = self._state.user_wallets.get(user_id)
            if not wallets or addr not in wallets:
                return False
            wallets.remove(addr)
            self._persist()
            return True

    def get_last_activity_ts(self, address: str) -> int:
        """Unix timestamp последней обработанной активности по кошельку."""
        with self._lock:
            return self._state.wallet_last_ts.get(address.lower(), 0)

    def set_last_activity_ts(self, address: str, ts: int) -> None:
        with self._lock:
            self._state.wallet_last_ts[address.lower()] = ts
            self._persist()

    def get_all_tracked_wallets_with_users(self) -> List[tuple[int, str]]:
        """Возвращает список (user_id, address) для всех отслеживаемых кошельков, включая «мой» кошелёк."""
        with self._lock:
            seen: set[tuple[int, str]] = set()
            out: List[tuple[int, str]] = []
            for uid, addrs in self._state.user_wallets.items():
                for addr in addrs:
                    key = (uid, addr)
                    if key not in seen:
                        seen.add(key)
                        out.append((uid, addr))
            for uid, addr in self._state.user_my_wallet.items():
                if addr and (uid, addr) not in seen:
                    seen.add((uid, addr))
                    out.append((uid, addr))
            return out

    def set_my_wallet(self, user_id: int, address: str) -> bool:
        """Сохраняет основной кошелёк пользователя. Возвращает True если изменилось."""
        addr = address.lower()
        with self._lock:
            old = self._state.user_my_wallet.get(user_id)
            self._state.user_my_wallet[user_id] = addr
            if addr not in self._state.wallet_last_ts:
                self._state.wallet_last_ts[addr] = int(time.time())
            self._persist()
            return old != addr

    def get_my_wallet(self, user_id: int) -> Optional[str]:
        """Возвращает адрес «моего» кошелька или None."""
        with self._lock:
            return self._state.user_my_wallet.get(user_id)

    def clear_my_wallet(self, user_id: int) -> bool:
        """Удаляет привязку «моего» кошелька. Возвращает True если был установлен."""
        with self._lock:
            if user_id not in self._state.user_my_wallet:
                return False
            del self._state.user_my_wallet[user_id]
            self._persist()
            return True

    def get_my_wallet_prefs(self, user_id: int) -> Dict[str, bool]:
        """Настройки уведомлений для «моего» кошелька."""
        with self._lock:
            prefs = self._state.my_wallet_prefs.get(user_id) or {}
            return {k: prefs.get(k, v) for k, v in DEFAULT_MY_WALLET_PREFS.items()}

    def set_my_wallet_prefs(self, user_id: int, **kwargs: bool) -> None:
        """Обновляет настройки уведомлений (notify_fills, notify_new_orders, notify_position_close)."""
        with self._lock:
            prefs = self._state.my_wallet_prefs.setdefault(user_id, dict(DEFAULT_MY_WALLET_PREFS))
            for k, v in kwargs.items():
                if k in DEFAULT_MY_WALLET_PREFS:
                    prefs[k] = v
            self._persist()

    def is_event_processed(self, wallet: str, event_id: str) -> bool:
        """Проверяет, обрабатывали ли мы уже это событие (защита от дублей)."""
        key = wallet.lower()
        with self._lock:
            lst = self._state.wallet_processed_events.get(key, [])
            return event_id in lst

    def mark_event_processed(self, wallet: str, event_id: str) -> None:
        """Помечает событие как обработанное."""
        if not event_id:
            return
        key = wallet.lower()
        with self._lock:
            lst = self._state.wallet_processed_events.setdefault(key, [])
            if event_id in lst:
                return
            lst.append(event_id)
            if len(lst) > MAX_PROCESSED_EVENT_IDS:
                self._state.wallet_processed_events[key] = lst[-MAX_PROCESSED_EVENT_IDS:]
            self._persist()

