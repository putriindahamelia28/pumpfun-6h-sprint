"""Dip-rider bot for the Pump.fun 6H Paper Sprint (agent-fun/replay/v2).

Protocol: the harness sends one hello, then one batch per slot, then done,
all as JSON lines on stdin; this bot answers every batch with exactly one
reply line on stdout (the orders decided on that slot, filling at slot+2).

Strategy (own design; family: dip rider with a flow filter and a pyramid):
a launch bursts, dumps, and sometimes comes back. The bot waits for the full
shape -- the coin first runs up, then falls at least dipFrac from its running
high, then recovers recFrac from the dip low while recent flow is positive --
and only then buys a small probe. Winners are pyramided into strength (an
add on each +addStep price step while flow stays positive) up to maxStake
and ridden with a trailing stop; losers are cut on a stop loss, a dev sell
or a max hold. One entry per coin, no re-entry.

Why this shape (dev window, 1222 mints): buying the opening tape loses
(oracle EV -1%..-7% per trade) because entries land after the first burst
and pay the top; the same coins' first dips are the entry instead (oracle
dip 50% / recovery 20%: +9.1% mean per trade; the shipped dip 40% /
recovery 15% scored better again in the full simulator). The 92 coins with
>=300 trades peak +100..800% from their 6th trade but crash 70-93% along
the way, so a tight stop kills the ride: the stop here is wide and the
trail does the work. Parameter choice prefers the middle of a flat,
profitable region over the single best cell (see README.md): neighbouring
cells (dip 0.4-0.5, recovery 0.15-0.2, stop 0.15-0.25, trail 0.25-0.35,
maxStake 0.8-2.0 SOL) all score +2.4..+5.1 SOL in the simulator.

Determinism: integer lamports throughout (no float money), no clock, no
randomness, no I/O or network, iteration only over insertion-ordered dicts,
so two graded runs give byte-identical action logs. Prices are float ratios
used only for comparisons, exactly like the reference pilots.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

# ---- tuned parameters (middle of a flat profitable region on the dev window) ----
MIN_BURST = 0.3        # coin must first run up this far over its create price
DIP_FRAC = 0.4         # dip: price at most (1 - DIP_FRAC) of the running high
REC_FRAC = 0.15        # recovery: price at least (1 + REC_FRAC) over the dip low
MAX_AGE = 20000        # latest slot age at which a dip/recovery may still trigger
MIN_REAL_SOL = 1_000_000_000  # real SOL at decision time, at least
FLOW_WINDOW = 60       # lookback (slots) for flow checks
MIN_FLOW = -1_000_000_000     # entry needs net SOL over FLOW_WINDOW >= this
FLOW_TRADES = 6        # buys among the last FLOW_TRADES trades, at least
MIN_BUYS = 4
PROBE = 120_000_000    # first buy (lamports); the 1%-of-real-reserve cap applies too
MAX_STAKE = 2_000_000_000     # most lamports into one coin in total
ADD_SOL = 300_000_000  # each pyramid add (lamports)
ADD_STEP = 0.15        # add only once price is this far above the last buy's price
ADD_MIN_FLOW = 0       # add only while net SOL over FLOW_WINDOW >= this
MIN_BUY = 8_000_000    # smallest buy worth sending (tx fees are 105k lamports)
BUY_SLIP_BPS = 10000
STOP_LOSS = 0.15       # exit when value falls to cost * (1 - STOP_LOSS)
TRAIL_ARM = 0.3        # trailing stop arms once value reached cost * (1 + TRAIL_ARM)
TRAIL = 0.25           # ...then exits on a fall of TRAIL from the peak value
MAX_HOLD = 3000        # exit after holding this many slots regardless
FADE_NET_SOL = 20_000_000_000  # exit when net SOL over FLOW_WINDOW < -this (off in practice)
EXIT_ON_DEV_SELL = True
STALE_SLOTS = 3000     # exit when no trade has hit the coin for this many slots
MAX_ENTRIES_PER_BATCH = 2

FEE_BPS = 125
BPS = 10000


def _sell_value(tokens, vq, vt):
    """What selling `tokens` against (vq, vt) would pay after curve fees."""
    if tokens <= 0 or vt <= 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    return q - (q * FEE_BPS + BPS - 1) // BPS


class _Coin:
    __slots__ = ("created", "creator", "create_price", "high", "low", "dipped",
                 "decided", "done", "complete", "dev_sold", "last_trade_slot", "trades")

    def __init__(self):
        self.created = -1
        self.creator = ""
        self.create_price = 0.0
        self.high = 0.0
        self.low = 0.0
        self.dipped = False
        self.decided = False
        self.done = False
        self.complete = False
        self.dev_sold = False
        self.last_trade_slot = -1
        self.trades = []  # list of (slot, is_buy, sol_lamports), insertion order


class _Held:
    __slots__ = ("opened", "peak_value", "invested", "last_buy_price", "exiting", "filled")

    def __init__(self, opened, invested, last_buy_price):
        self.opened = opened
        self.peak_value = 0
        self.invested = invested
        self.last_buy_price = last_buy_price
        self.exiting = False
        self.filled = False


class DipRider:
    def __init__(self):
        self.coins = {}   # mint -> _Coin, first-seen order
        self.held = {}    # mint -> _Held, insertion order

    def _coin(self, mint):
        c = self.coins.get(mint)
        if c is None:
            c = _Coin()
            self.coins[mint] = c
        return c

    @staticmethod
    def _flow(coin, now, window):
        net = 0
        for slot, is_buy, sol in reversed(coin.trades):
            if slot <= now - window:
                break
            net += sol if is_buy else -sol
        return net

    def on_batch(self, state, batch):
        now = batch["slot"]
        # A sell that came back (filled / rejected / failed) frees the position
        # for another exit attempt; a filled buy arms pyramid adds.
        for f in batch["fills"]:
            h = self.held.get(f["mint"])
            if h is None:
                continue
            if f["side"] == "sell":
                h.exiting = False
            if f["side"] == "buy" and f["status"] == "filled":
                h.filled = True

        touched = []
        for e in batch["events"]:
            kind = e["event"]
            if kind == "CreateEvent":
                c = self._coin(e["mint"])
                c.created = e["slot"]
                c.creator = e["creator"]
                vt = int(e["virtual_token_reserves"])
                c.create_price = int(e["virtual_quote_reserves"]) / vt if vt else 0.0
                c.high = c.create_price
                c.last_trade_slot = e["slot"]
            elif kind == "TradeEvent":
                c = self._coin(e["mint"])
                vt = int(e["virtual_token_reserves"])
                price = int(e["virtual_quote_reserves"]) / vt if vt else 0.0
                c.trades.append((e["slot"], e["is_buy"], int(e["sol_amount"])))
                c.last_trade_slot = e["slot"]
                if not e["is_buy"] and e["user"] == c.creator:
                    c.dev_sold = True
                if not c.dipped:
                    if price > c.high:
                        c.high = price
                    elif c.high >= c.create_price * (1 + MIN_BURST) and price <= c.high * (1 - DIP_FRAC):
                        c.dipped = True
                        c.low = price
                elif price < c.low:
                    c.low = price
                if not touched or touched[-1] != e["mint"]:
                    if e["mint"] not in touched:
                        touched.append(e["mint"])
            else:  # CompleteEvent
                self._coin(e["mint"]).complete = True

        # Positions the harness force-closed (complete / flatten) disappear
        # from state.positions; drop their held records once nothing is pending.
        for mint in list(self.held):
            if mint not in state.positions:
                pending = False
                for po in state.pending.values():
                    if po.order["mint"] == mint:
                        pending = True
                        break
                if not pending:
                    del self.held[mint]
                    self._coin(mint).done = True

        orders = []
        cap = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports()
        marks = {m["mint"]: m for m in batch["marks"]}
        pending_mints = set()
        for po in state.pending.values():
            pending_mints.add(po.order["mint"])

        def value_of(mint, tokens):
            mk = marks.get(mint)
            cv = state.curves.get(mint)
            if mk is not None:
                vq = int(mk["virtual_quote_reserves"])
                vt = int(mk["virtual_token_reserves"])
            elif cv is not None:
                vq = cv.virtual_quote_reserves
                vt = cv.virtual_token_reserves
            else:
                return 0
            if vq == 0 or vt == 0:
                return 0
            v = _sell_value(tokens, vq, vt)
            return v - tx if v > tx else 0

        # 1. Exits.
        for mint, h in self.held.items():
            if len(orders) >= cap:
                break
            pos = state.positions.get(mint)
            c = self.coins.get(mint)
            if pos is None or c is None or c.complete:
                continue
            if h.exiting or mint in pending_mints:
                continue
            value = value_of(mint, pos.token_amount)
            cost = pos.cost_lamports
            if value > h.peak_value:
                h.peak_value = value
            do_exit = False
            if cost > 0:
                if value * BPS <= cost * (BPS - round(STOP_LOSS * 10000)):
                    do_exit = True
                elif (h.peak_value * BPS >= cost * (BPS + round(TRAIL_ARM * 10000))
                        and value * BPS <= h.peak_value * (BPS - round(TRAIL * 10000))):
                    do_exit = True
            if not do_exit and now - h.opened >= MAX_HOLD:
                do_exit = True
            if not do_exit and EXIT_ON_DEV_SELL and c.dev_sold:
                do_exit = True
            if not do_exit and self._flow(c, now, FLOW_WINDOW) < -FADE_NET_SOL:
                do_exit = True
            if not do_exit and now - c.last_trade_slot >= STALE_SLOTS:
                do_exit = True
            if not do_exit:
                continue
            h.exiting = True
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount, "max_slippage_bps": 10000})
            pending_mints.add(mint)

        # 2. Pyramid adds into strength.
        for mint, h in self.held.items():
            if len(orders) >= cap:
                break
            pos = state.positions.get(mint)
            c = self.coins.get(mint)
            cv = state.curves.get(mint)
            if pos is None or c is None or cv is None or c.complete:
                continue
            if h.exiting or not h.filled or mint in pending_mints:
                continue
            if h.invested >= MAX_STAKE:
                continue
            price = cv.virtual_quote_reserves / cv.virtual_token_reserves
            if price < h.last_buy_price * (1 + ADD_STEP):
                continue
            if self._flow(c, now, FLOW_WINDOW) < ADD_MIN_FLOW:
                continue
            amount = ADD_SOL
            room = MAX_STAKE - h.invested
            if amount > room:
                amount = room
            size_cap = state.max_buy_lamports(mint) * 97 // 100
            if amount > size_cap:
                amount = size_cap
            if amount < MIN_BUY:
                continue
            if state.free_cash_lamports() - amount - tx < 0:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount, "max_slippage_bps": BUY_SLIP_BPS})
            h.invested += amount
            h.last_buy_price = price
            pending_mints.add(mint)

        # 3. New entries: dipped coins recovering with positive flow.
        entries = 0
        free = state.free_cash_lamports()
        for mint in touched:
            if len(orders) >= cap or entries >= MAX_ENTRIES_PER_BATCH:
                break
            c = self.coins.get(mint)
            if c is None or c.decided or c.done or c.complete or c.created < 0:
                continue
            if not c.dipped:
                continue
            if now - c.created > MAX_AGE:
                c.decided = True
                continue
            if state.committed_position_count() >= state.hello["caps"]["max_open_positions"]:
                continue
            cv = state.curves.get(mint)
            if cv is None:
                continue
            price = cv.virtual_quote_reserves / cv.virtual_token_reserves
            if price < c.low * (1 + REC_FRAC):
                continue
            if cv.real_quote_reserves < MIN_REAL_SOL:
                continue
            if self._flow(c, now, FLOW_WINDOW) < MIN_FLOW:
                continue
            buys = 0
            n = FLOW_TRADES if len(c.trades) >= FLOW_TRADES else len(c.trades)
            for i in range(len(c.trades) - n, len(c.trades)):
                if c.trades[i][1]:
                    buys += 1
            if buys < MIN_BUYS:
                continue
            c.decided = True
            amount = PROBE
            size_cap = state.max_buy_lamports(mint) * 97 // 100
            if amount > size_cap:
                amount = size_cap
            if amount < MIN_BUY:
                continue
            if free - amount - tx < 0:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount, "max_slippage_bps": BUY_SLIP_BPS})
            self.held[mint] = _Held(now, amount, price)
            free -= amount + tx
            entries += 1
            pending_mints.add(mint)
        return orders


_BOT = DipRider()


def _on_batch(state, batch):
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(_on_batch)
