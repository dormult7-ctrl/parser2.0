from __future__ import annotations

import asyncio
import logging
import sys

from config import Config
from polymarket_client import PolymarketClient
from spread_scanner import SpreadScanner
from storage import Storage
from telegram_bot import build_application


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def main() -> None:
    setup_logging()

    try:
        config = Config.from_env()
    except Exception as exc:
        print(f"Failed to load config from environment: {exc}", file=sys.stderr)
        raise

    storage = Storage(path=config.storage_path, default_threshold_cents=config.spread_threshold_cents)
    polymarket_client = PolymarketClient(base_url=config.polymarket_base_url)

    scanner = SpreadScanner(
        config=config,
        storage=storage,
        client=polymarket_client,
    )

    application = build_application(config=config, storage=storage, scanner=scanner)

    # Workaround for Python 3.14 where no default event loop exists
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

    try:
        application.run_polling()
    except KeyboardInterrupt:
        print("Interrupted by user.")
    finally:
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(polymarket_client.close())
        except Exception:
            logging.getLogger(__name__).exception("Failed to close PolymarketClient session")
        try:
            wt = application.bot_data.get("wallet_tracker")
            if wt and hasattr(wt, "close"):
                loop.run_until_complete(wt.close())
        except Exception:
            logging.getLogger(__name__).exception("Failed to close WalletTracker session")


if __name__ == "__main__":
    main()

