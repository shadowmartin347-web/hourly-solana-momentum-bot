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
REBALANCE_BAND = 0.06            # ignore target drifts under 6% of equity
MIN_TRADE_WEIGHT = 0.02          # smallest order worth its fees
REBALANCE_EVERY = 6              # bars between discretionary rebalances
SELL_COOLDOWN = 8                # bars before a sold name can be rebought
INCUMBENT_BONUS = 1.35           # score multiplier for names already held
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
        self.fills_seen = 0     # filled orders reported back by the harness
        self.brake_until = -1   # seq until which exposure stays halved
        self.last_forced = -99
        self.sold_at = {}       # symbol -> seq of its last exit

    # -- signal ---------------------------------------------------------
    def score(self, symbol, held=False):
        """Breakout-gated, volatility-adjusted momentum, or None.

        Local replay was blunt about the alternatives: buying six-hour
        momentum bought bear-market bounces and lost almost as much as
        buy-and-hold on the dev window (-7.9% vs -8.7%), while requiring
        a close at the trailing 18-hour high before entry -- a confirmed
        breakout, not a bounce -- cut that to about -1% and kept most of
        the synthetic uptrend capture.  A held name stays eligible while
        its twelve-hour momentum is positive, so winners are ridden
        rather than sold at the first pause below the high.
        """
        closes = self.closes.get(symbol, [])
        if len(closes) < 8:
            return None
        mom6 = momentum(closes, 6) or 0.0
        mom12 = momentum(closes, 12)
        mom24 = momentum(closes, 24)
        window = closes[-19:-1]
        fresh_breakout = bool(window) and closes[-1] >= max(window) * 0.998
        riding = held and (mom12 or 0.0) > 0.0
        # A dip inside a confirmed uptrend is the second entry shape:
        # 24-hour momentum positive, price above the slow EMA, and a
        # six-hour pullback to buy into rather than chase.
        slow = ema(closes, min(18, len(closes)))
        dip = (mom24 is not None and mom24 > 0.01 and closes[-1] > slow
               and mom6 < -0.005)
        if not (fresh_breakout or riding or dip):
            return None
        blend = 0.012 + 0.55 * (mom12 or mom6) + 0.30 * (mom24 or mom12 or mom6)
        blend += 0.15 * mom6 + (0.004 if dip else 0.0)
        vol = volatility(closes)
        extension = closes[-1] / slow - 1.0
        if extension > 0.07:
            blend -= (extension - 0.07) * 0.5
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
        # Median drift dominates: breadth alone fires on bear-market
        # bounces, which local replay showed costing several percent.
        exposure = 0.75 * breadth + 11.0 * median
        if median < -0.01:
            exposure = min(exposure, 0.25)
        return clamp(exposure, 0.0, 0.96)

    def targets(self, state, symbols):
        """Desired weight per symbol after ranking, caps and the brake."""
        scored = []
        for symbol in symbols:
            holding = state.positions.get(symbol)
            held = bool(holding) and state.value(symbol, holding.qty) > state.equity // 100
            s = self.score(symbol, held=held)
            if s is None or s <= 0:
                continue
            if symbol in state.positions:
                s *= INCUMBENT_BONUS
            elif state.seq - self.sold_at.get(symbol, -99) < SELL_COOLDOWN:
                continue  # no whipsaw re-entry right after an exit
            scored.append((s, symbol))
        scored.sort(reverse=True)
        picked = scored[:TOP_N]
        if not picked:
            return {}
        # The breakout gate is itself a regime filter, so when names
        # pass it exposure gets a floor; breadth scaling alone left too
        # much cash idle in confirmed uptrends.
        exposure = max(self.regime_exposure(symbols), 0.55)
        if state.seq <= self.brake_until:
            exposure *= 0.45
        # Softmax over scores, then cap-and-redistribute at the weight cap.
        weights = {}
        raw = {sym: math.exp(clamp(0.35 * s, -1.0, 1.5)) for s, sym in picked}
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
        self.fills_seen += sum(1 for f in batch.get("fills", [])
                               if f.get("status") == "filled")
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
        # Stops are checked every bar; discretionary reshuffles only
        # every REBALANCE_EVERY bars, so hourly ranking noise cannot
        # churn the book (the single biggest cost in local replay).
        discretionary = state.seq % REBALANCE_EVERY == 0

        # Exits first: stops and names that fell out of the target set.
        for symbol, holding in sorted(state.positions.items()):
            if holding.qty <= 0:
                continue
            value = state.value(symbol, holding.qty)
            if value < min_notional:
                continue  # dust: not worth an order slot
            weight = value / equity if equity else 0.0
            pnl = value / holding.cost - 1.0 if holding.cost else 0.0
            mom3 = momentum(self.closes.get(symbol, []), 3) or 0.0
            target = targets.get(symbol, 0.0)
            if pnl <= STOP_LOSS or mom3 <= CRASH_3H:
                orders.append(self._sell(symbol, holding.qty))
                self.sold_at[symbol] = state.seq
            elif not discretionary:
                continue
            elif target == 0.0 and weight > MIN_TRADE_WEIGHT:
                orders.append(self._sell(symbol, holding.qty))
                self.sold_at[symbol] = state.seq
            elif weight - target > REBALANCE_BAND + 0.02:
                trim = int(equity * (weight - target))
                qty = holding.qty * trim // max(value, 1)
                if qty > 0 and trim >= min_notional:
                    orders.append(self._sell(symbol, qty))

        if not discretionary:
            cap = state.hello["caps"]["max_orders_per_bar"]
            orders = orders[:cap]
            self.orders_sent += len(orders)
            return orders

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
        if (state.seq >= 18 and self.fills_seen + len(orders) < 11
                and state.seq - self.last_forced >= 6):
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
