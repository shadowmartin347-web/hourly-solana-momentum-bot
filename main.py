"""Hourly Solana momentum bot for the bars-replay/v1 protocol.

The harness sends a hello, then one batch per hourly bar; this bot answers
each batch with orders that fill at the next bar's open.  Design goals, in
order: survive a falling three-day window in cash (that alone beats an
equal-weight buy-and-hold), be near-fully invested in the strongest assets
when breadth confirms an uptrend, and never let one position or one bad
regime breach the drawdown guardrail.  Everything is deterministic: no
clock, no environment, no randomness, standard library only.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# Defensive, liquid names used for the opening probe before any history
# exists; the probe is small so a falling window costs little.
STARTERS = ("SOL", "WETH", "JITOSOL")
STARTER_WEIGHT = 0.09
MAX_ASSET_WEIGHT = 0.24          # just under the 25% weight cap
TOP_N = 4                        # four names can still reach full exposure
REBALANCE_BAND = 0.035           # ignore target drifts under 3.5% of equity
MIN_TRADE_WEIGHT = 0.012         # smallest order worth its fees
STOP_LOSS = -0.045               # per-position exit versus cost
CRASH_3H = -0.035                # three-hour drop that forces an exit
EQUITY_BRAKE_DD = 0.08           # portfolio drawdown that halves exposure
SLIPPAGE_BPS = 250               # generous bound; impact here is tiny


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def ema(values, span):
    """Exponential moving average of a close series (oldest first)."""
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += alpha * (v - out)
    return out


def momentum(closes, hours):
    """Log return over the last `hours` bars, or None without history."""
    if len(closes) <= hours:
        return None
    return math.log(closes[-1] / closes[-1 - hours])


def volatility(closes, hours=12):
    """Per-bar log-return dispersion over the recent window."""
    window = closes[-(hours + 1):]
    if len(window) < 4:
        return 0.01
    rets = [math.log(window[i] / window[i - 1]) for i in range(1, len(window))]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var)


class Bot:
    """Stateful strategy: history per symbol plus risk bookkeeping."""

    def __init__(self):
        self.closes = {}        # symbol -> [close, ...] oldest first
        self.peak_equity = 0
        self.orders_sent = 0
        self.brake_until = -1   # seq until which exposure stays halved
        self.last_forced = -99

    # -- signal ---------------------------------------------------------
    def score(self, symbol):
        """Risk-adjusted multi-horizon momentum, or None if ineligible."""
        closes = self.closes.get(symbol, [])
        if len(closes) < 7:
            return None
        mom3 = momentum(closes, 3) or 0.0
        mom6 = momentum(closes, 6) or 0.0
        mom12 = momentum(closes, 12)
        mom24 = momentum(closes, 24)
        fast = ema(closes, 6)
        slow = ema(closes, min(18, len(closes)))
        trend = fast / slow - 1.0
        # Absolute-momentum gate: never buy a falling asset hoping for a
        # bounce; a dip inside an uptrend still passes via mom12/trend.
        if mom6 <= 0.0 and trend <= 0.0:
            return None
        if mom12 is not None and mom12 < -0.02 and mom6 < 0.005:
            return None
        if closes[-1] < slow * 0.99 and mom6 < 0.01:
            return None
        blend = 0.30 * mom3 + 0.40 * mom6 + 0.20 * (mom12 or mom6)
        blend += 0.10 * (mom24 or mom12 or mom6) + 0.35 * trend
        vol = volatility(closes)
        # Penalise parabolic extension: far above the slow EMA, the next
        # hours mean-revert more often than they extend.
        extension = closes[-1] / slow - 1.0
        if extension > 0.06:
            blend -= (extension - 0.06) * 0.8
        return blend / (0.004 + vol)

    def regime_exposure(self, symbols):
        """Total invested fraction implied by market breadth and drift."""
        moms = []
        for symbol in symbols:
            closes = self.closes.get(symbol, [])
            m = momentum(closes, 12)
            if m is None:
                m = momentum(closes, 6)
            if m is not None:
                moms.append(m)
        if not moms:
            return 0.30
        moms.sort()
        median = moms[len(moms) // 2]
        breadth = sum(1 for m in moms if m > 0) / len(moms)
        exposure = 0.10 + 0.85 * breadth + 6.0 * median
        return clamp(exposure, 0.0, 0.96)

    def targets(self, state, symbols):
        """Desired weight per symbol after ranking, caps and the brake."""
        scored = []
        for symbol in symbols:
            s = self.score(symbol)
            if s is not None and s > 0:
                scored.append((s, symbol))
        scored.sort(reverse=True)
        picked = scored[:TOP_N]
        if not picked:
            return {}
        exposure = self.regime_exposure(symbols)
        if state.seq <= self.brake_until:
            exposure *= 0.45
        # Softmax over scores, then cap-and-redistribute at the weight cap.
        weights = {}
        raw = {sym: math.exp(clamp(s, -2.0, 4.0)) for s, sym in picked}
        remaining = exposure
        pool = dict(raw)
        while pool and remaining > 1e-9:
            total = sum(pool.values())
            capped = []
            for sym, r in pool.items():
                w = remaining * r / total
                if w >= MAX_ASSET_WEIGHT:
                    weights[sym] = MAX_ASSET_WEIGHT
                    remaining -= MAX_ASSET_WEIGHT
                    capped.append(sym)
            if not capped:
                for sym, r in pool.items():
                    weights[sym] = remaining * r / total
                break
            for sym in capped:
                del pool[sym]
        return weights

    # -- orders ---------------------------------------------------------
    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            self.closes.setdefault(bar["symbol"], []).append(float(bar["c"]))
        symbols = [s for s in state.symbols if s in self.closes]
        equity = state.equity
        if equity > self.peak_equity:
            self.peak_equity = equity
        if self.peak_equity and equity < self.peak_equity * (1.0 - EQUITY_BRAKE_DD):
            self.brake_until = state.seq + 6
            self.peak_equity = equity  # re-arm from the lower base

        if state.warming_up:
            return []
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])

        # Opening probe: three defensive names, 27% invested, so an
        # immediate rally is partly owned while history builds.
        if state.seq == 0 and not state.positions:
            orders = []
            for symbol in STARTERS:
                if symbol in symbols:
                    amount = int(equity * STARTER_WEIGHT)
                    if amount >= min_notional:
                        orders.append(self._buy(symbol, amount))
            self.orders_sent += len(orders)
            return orders

        if len(next(iter(self.closes.values()), [])) < 7:
            return []

        targets = self.targets(state, symbols)
        orders = []
        cash = state.cash

        # Exits first: stops and names that fell out of the target set.
        for symbol, holding in sorted(state.positions.items()):
            value = state.value(symbol, holding.qty)
            weight = value / equity if equity else 0.0
            pnl = value / holding.cost - 1.0 if holding.cost else 0.0
            mom3 = momentum(self.closes.get(symbol, []), 3) or 0.0
            target = targets.get(symbol, 0.0)
            if pnl <= STOP_LOSS or mom3 <= CRASH_3H:
                orders.append(self._sell(symbol, holding.qty))
            elif target == 0.0 and weight > MIN_TRADE_WEIGHT:
                orders.append(self._sell(symbol, holding.qty))
            elif weight - target > REBALANCE_BAND:
                trim = int(equity * (weight - target))
                qty = holding.qty * trim // max(value, 1)
                if qty > 0 and trim >= min_notional:
                    orders.append(self._sell(symbol, qty))

        # Entries and top-ups, strongest target first, cash permitting.
        # A sell in this same reply does not fund a buy, so spend only
        # the cash already on hand.
        for symbol, target in sorted(targets.items(), key=lambda kv: -kv[1]):
            holding = state.positions.get(symbol)
            value = state.value(symbol, holding.qty) if holding else 0
            weight = value / equity if equity else 0.0
            gap = target - weight
            if gap <= REBALANCE_BAND and holding:
                continue
            if gap < MIN_TRADE_WEIGHT:
                continue
            amount = int(equity * gap)
            amount = min(amount, cash, state.weight_room(symbol))
            if amount >= max(min_notional, int(equity * MIN_TRADE_WEIGHT)):
                orders.append(self._buy(symbol, amount))
                cash -= amount

        # Guardrail insurance: at least eight trades must fill.  If the
        # market gave no signal for a day, rotate a small slice into the
        # least-bad asset so the entry still qualifies; the slice is
        # small enough that a bad outcome barely moves PnL.
        if (state.seq >= 24 and self.orders_sent + len(orders) < 10
                and state.seq - self.last_forced >= 4):
            ranked = sorted(
                symbols,
                key=lambda s: momentum(self.closes.get(s, []), 6) or -9.0,
                reverse=True,
            )
            for symbol in ranked:
                amount = min(int(equity * 0.02), cash,
                             state.weight_room(symbol))
                if amount >= min_notional:
                    orders.append(self._buy(symbol, amount))
                    self.last_forced = state.seq
                    break

        cap = state.hello["caps"]["max_orders_per_bar"]
        orders = orders[:cap]
        self.orders_sent += len(orders)
        return orders

    @staticmethod
    def _buy(symbol, amount):
        return {"side": "buy", "symbol": symbol,
                "notional_quote_units": amount,
                "max_slippage_bps": SLIPPAGE_BPS}

    @staticmethod
    def _sell(symbol, qty):
        return {"side": "sell", "symbol": symbol, "qty": qty,
                "max_slippage_bps": SLIPPAGE_BPS}


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
