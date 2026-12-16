"""
Real-Time Tick-to-Footprint Aggregator for Kotak Neo WebSocket Feeds.
Classifies live trades using Quote Rule (LTP vs Best Bid/Ask) into Bid x Ask price bins,
detects Diagonal & Stacked Imbalances, POC, Candle Delta, Delta%, and Min/Max Delta.
NOTE: Safe Paper-Trading analytics engine only (no live order execution).
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class FootprintRow:
    price: float
    bid_vol: int = 0
    ask_vol: int = 0
    buy_imbalance: bool = False
    sell_imbalance: bool = False


@dataclass
class FootprintCandle:
    bucket_ts: int
    tick_size: float
    open_price: Optional[float] = None
    high_price: Optional[float] = None
    low_price: Optional[float] = None
    close_price: Optional[float] = None
    running_delta: int = 0
    max_delta: int = 0
    min_delta: int = 0
    rows: Dict[float, FootprintRow] = field(default_factory=dict)

    def _snap(self, price: float) -> float:
        return round(round(price / self.tick_size) * self.tick_size, 2)

    def add_tick(self, ltp: float, ltq: int, best_bid: float, best_ask: float) -> None:
        """Aggregate one live trade tick into Bid or Ask volume at its snapped price bin."""
        if ltq <= 0:
            return
        if self.open_price is None:
            self.open_price = self.high_price = self.low_price = ltp
        else:
            self.high_price = max(self.high_price, ltp)
            self.low_price = min(self.low_price, ltp)
        self.close_price = ltp

        bin_price = self._snap(ltp)
        if bin_price not in self.rows:
            self.rows[bin_price] = FootprintRow(price=bin_price)

        # Quote rule: trades at/above best ask count as aggressive buy; at/below best bid as aggressive sell.
        if best_ask > 0 and ltp >= best_ask:
            self.rows[bin_price].ask_vol += ltq
            self.running_delta += ltq
        elif best_bid > 0 and ltp <= best_bid:
            self.rows[bin_price].bid_vol += ltq
            self.running_delta -= ltq
        else:
            mid = (best_bid + best_ask) / 2.0 if (best_bid > 0 and best_ask > 0) else ltp
            if ltp >= mid:
                self.rows[bin_price].ask_vol += ltq
                self.running_delta += ltq
            else:
                self.rows[bin_price].bid_vol += ltq
                self.running_delta -= ltq

        self.max_delta = max(self.max_delta, self.running_delta)
        self.min_delta = min(self.min_delta, self.running_delta)

    def analyze(self, ratio: float = 3.0, min_vol: int = 40) -> dict:
        """Compute diagonal imbalances, stacked imbalance flags, POC, and rich Delta details."""
        prices: List[float] = sorted(self.rows.keys())
        total_bid = 0
        total_ask = 0
        poc_price = None
        poc_vol = -1
        buy_streak = 0
        sell_streak = 0
        max_buy_streak = 0
        max_sell_streak = 0
        buy_imb_count = 0
        sell_imb_count = 0

        for i, p in enumerate(prices):
            row = self.rows[p]
            row.buy_imbalance = False
            row.sell_imbalance = False
            total_bid += row.bid_vol
            total_ask += row.ask_vol

            row_vol = row.bid_vol + row.ask_vol
            if row_vol > poc_vol:
                poc_vol = row_vol
                poc_price = p

            if i > 0:
                lower = self.rows[prices[i - 1]]
                if row.ask_vol >= min_vol and row.ask_vol >= max(1, lower.bid_vol) * ratio:
                    row.buy_imbalance = True
                    buy_imb_count += 1
                    buy_streak += 1
                    max_buy_streak = max(max_buy_streak, buy_streak)
                else:
                    buy_streak = 0

            if i < len(prices) - 1:
                upper = self.rows[prices[i + 1]]
                if row.bid_vol >= min_vol and row.bid_vol >= max(1, upper.ask_vol) * ratio:
                    row.sell_imbalance = True
                    sell_imb_count += 1
                    sell_streak += 1
                    max_sell_streak = max(max_sell_streak, sell_streak)
                else:
                    sell_streak = 0

        total_vol = total_bid + total_ask
        delta = total_ask - total_bid
        delta_pct = round((delta / total_vol) * 100.0, 1) if total_vol > 0 else 0.0
        stacked_buy = max_buy_streak >= 3
        stacked_sell = max_sell_streak >= 3

        is_green = (self.close_price or 0) >= (self.open_price or 0)
        if stacked_buy and delta > 0 and is_green:
            candle_type = "STACKED BUY IMB"
        elif stacked_sell and delta < 0 and not is_green:
            candle_type = "STACKED SELL IMB"
        elif stacked_buy and not is_green:
            candle_type = "BUY TRAP / ABSORPTION"
        elif stacked_sell and is_green:
            candle_type = "SELL TRAP / ABSORPTION"
        elif buy_imb_count > sell_imb_count and delta > 0:
            candle_type = "BUY IMBALANCE"
        elif sell_imb_count > buy_imb_count and delta < 0:
            candle_type = "SELL IMBALANCE"
        else:
            candle_type = "BALANCED"

        return {
            "total_bid": total_bid,
            "total_ask": total_ask,
            "delta": delta,
            "delta_pct": delta_pct,
            "max_delta": self.max_delta,
            "min_delta": self.min_delta,
            "total_volume": total_vol,
            "poc": poc_price,
            "buy_imb_count": buy_imb_count,
            "sell_imb_count": sell_imb_count,
            "stacked_buy": stacked_buy,
            "stacked_sell": stacked_sell,
            "candle_type": candle_type,
        }


if __name__ == "__main__":
    sample = FootprintCandle(bucket_ts=0, tick_size=5.0)
    ticks = [
        (24200, 50, 24199, 24200),
        (24205, 160, 24204, 24205),
        (24210, 180, 24209, 24210),
        (24215, 210, 24214, 24215),
    ]
    for ltp, ltq, bid, ask in ticks:
        sample.add_tick(ltp, ltq, bid, ask)
    print("Sample Footprint Summary:", sample.analyze())
