"""
Phase 2 Starter Template: Kotak Neo Read-Only Market Data + Paper Trading.
NOTE: Requires Python 3.11+ and official Kotak Neo Python SDK (`neo_api_client`).
Safety lock: Live order execution is intentionally disabled.
"""

import os

PAPER_TRADING_ONLY = True
ENABLE_LIVE_ORDERS = False


def assert_safe_mode():
    """Ensure live orders cannot be placed from this prototype."""
    if not PAPER_TRADING_ONLY or ENABLE_LIVE_ORDERS:
        raise RuntimeError("Safety Lock: Live trading is disabled in this prototype.")


def main():
    assert_safe_mode()
    print("Kotak Safe Paper Trader - Phase 2 Template")
    print("Status: PAPER_TRADING_ONLY =", PAPER_TRADING_ONLY)
    print("Next step: Install Python + neo_api_client and load credentials from local .env")


if __name__ == "__main__":
    main()
