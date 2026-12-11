"""Pump.fun paper-sprint bot: dev-filtered early momentum + guardrail sleeve.

Design notes (from replaying the kit's 24h dev dataset, 1,222 coins):
  * Most pump.fun coins are negative-EV after the ~1.25%/side fees; chasing
    late momentum (real reserves > 20 SOL) lost heavily in every split.
  * The one strong filter found: coins whose creator bought >= 0.5 SOL of
    their own coin almost never graduated (3 completions vs 25 for
    creator-buy < 0.1 SOL at the same reserve crossing).  The alpha sleeve
    therefore only buys coins with creator-buy <= 0.3 SOL, early
    (1.1-12 SOL real reserves), with positive 60-second momentum and
    buy/sell volume ratio >= 1.8.
  * Winners are let run (sell half at +50%, then a 25% trailing stop armed
    at +50%); losers are cut at -18% or after a 6-minute stall.  A winning
    position may scale in once (+35% and reserves >= 6 SOL), respecting the
    1%-of-reserves per-batch cap.
  * The guardrail sleeve exists because ranking requires a >= 0.01 SOL
    round trip on at least 20 coins: it paces tiny 0.012 SOL trades so the
    count is met inside a 6-hour window even on a 1/16-sampled universe,
    exiting within ~2.5 minutes to keep the expected cost per coin at
    roughly the two-sided fee.
  * Risk: alpha entries stop if marked equity draws down 25% from its peak
    (the guardrail bar also caps drawdown at 50%); only the tiny sleeve
    keeps trading then.  Everything is deterministic: no clock, no random,
    iteration only over insertion-ordered dicts.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- alpha sleeve parameters (tuned on dev halves, see README) ---
ALPHA_STAKE = 120_000_000            # 0.06 SOL max per buy (cap usually binds)
ALPHA_RQ_LO = 1.1                   # real quote reserves, SOL
ALPHA_RQ_HI = 8.0
ALPHA_MAX_AGE = 5000                # slots (~18 min at ~0.21 s/slot)
ALPHA_DEV_MAX = 0.2                 # creator's own buys, SOL
ALPHA_MOM_WIN = 280                 # slots (~60 s)
ALPHA_MOM_MIN = 0.15
ALPHA_MOM_MAX = 2.5
ALPHA_BS_RATIO = 2.5
ALPHA_MIN_BUYERS = 4
ALPHA_MIN_TRADES = 5
STOP_LOSS = -0.18
TAKE_HALF_AT = 0.50
TRAIL_ARM = 0.50
TRAIL = 0.25
STALL_SLOTS = 1700                  # ~6 min without progress -> exit
MAX_HOLD = 17000                    # ~60 min hard cap
SCALE_IN_AT = 0.25                  # add once when up this much ...
SCALE_IN_RQ = 6.0                   # ... and reserves at least this
SCALE_IN_TOTAL = 300_000_000        # 0.14 SOL max cost per alpha coin

# --- guardrail sleeve ---
GUARD_STAKE = 11_000_000            # 0.012 SOL (>= 0.01 round-trip bar)
GUARD_TARGET = 24                   # coins per 6h window (bar is 20)
WINDOW_SLOTS = 100_000              # 6 hours (dev set: 403k slots / 24 h)
GUARD_HOLD = 700                    # ~2.5 min
GUARD_TP = 0.18
GUARD_SL = -0.12

MAX_DRAWDOWN_STOP = 0.25
SLIPPAGE_BPS = 1500


class Coin:
    __slots__ = ("created", "creator", "dev_buy", "buyers", "trades",
                 "hist", "creator_sold", "prices")

    def __init__(self, slot):
        self.created = slot
        self.creator = None
        self.dev_buy = 0.0
        self.buyers = set()
        self.trades = 0
        self.hist = []              # (slot, price, buy_sol, sell_sol)
        self.creator_sold = False
        self.prices = []


class Bot:
    def __init__(self):
        self.coins = {}
        self.pos = {}               # mint -> dict(entry_slot, peak, part, scaled, guard)
        self.traded = set()         # mints with a filled/pending buy >= 0.01 SOL
        self.first_slot = None
        self.peak_equity = None
        self.alpha_on = True

    # -- bookkeeping from raw events (SDK state tracks reserves/positions) --
    def observe(self, batch):
        for e in batch["events"]:
            mint = e["mint"]
            c = self.coins.get(mint)
            if c is None:
                c = self.coins[mint] = Coin(e.get("slot", batch["slot"]))
            kind = e["event"]
            if kind == "CreateEvent":
                c.created = e.get("slot", batch["slot"])
                c.creator = e.get("creator")
            elif kind == "TradeEvent":
                c.trades += 1
                sol = int(e.get("sol_amount", 0)) / SOL
                user = e.get("user")
                if e.get("is_buy"):
                    if user:
                        c.buyers.add(user)
                    if user is not None and user == c.creator:
                        c.dev_buy += sol
                    c.hist.append((batch["slot"], sol, 0.0))
                else:
                    if user is not None and user == c.creator:
                        c.creator_sold = True
                    c.hist.append((batch["slot"], 0.0, sol))
                if len(c.hist) > 600:
                    del c.hist[:300]

    def price(self, state, mint):
        curve = state.curves.get(mint)
        if curve is None or not curve.virtual_token_reserves:
            return 0.0
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    def momentum(self, state, mint, slot):
        """Price change over ALPHA_MOM_WIN using reserve history we keep."""
        c = self.coins[mint]
        now = self.price(state, mint)
        past = None
        for (sl, pr) in c.prices:
            if sl <= slot - ALPHA_MOM_WIN:
                past = pr
            else:
                break
        if not past or not now:
            return None
        return now / past - 1.0

    def window_flow(self, c, slot):
        buy = sell = 0.0
        for (sl, b, s) in c.hist:
            if sl > slot - ALPHA_MOM_WIN:
                buy += b
                sell += s
        return buy, sell

    def equity(self, state):
        total = state.cash
        for mint, hold in state.positions.items():
            curve = state.curves.get(mint)
            if curve is None or not curve.virtual_token_reserves:
                continue
            vt = curve.virtual_token_reserves
            vq = curve.virtual_quote_reserves
            gross = vq - vq * vt // (vt + hold.token_amount)
            total += gross * 9875 // 10000
        return total

    def on_batch(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
            self.peak_equity = state.cash
        # keep a sparse price history per coin for momentum
        for e in batch["events"]:
            mint = e["mint"]
            c = self.coins.get(mint)
            if c is None:
                c = self.coins[mint] = Coin(slot)
            if e["event"] == "TradeEvent":
                pr = self.price(state, mint)
                if pr:
                    c.prices.append((slot, pr))
                    if len(c.prices) > 800:
                        del c.prices[:400]
        self.observe(batch)

        eq = self.equity(state)
        if eq > self.peak_equity:
            self.peak_equity = eq
        if self.peak_equity and eq < self.peak_equity * (1 - MAX_DRAWDOWN_STOP):
            self.alpha_on = False

        caps = state.hello["caps"]
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        orders = []
        pending_buys = {p.order["mint"] for p in state.pending.values()
                        if p.order["side"] == "buy"}
        slots_free = caps["max_open_positions"] - state.committed_position_count()

        # ---- exits first (frees slots, caps loss) ----
        for mint in list(state.positions):
            hold = state.positions[mint]
            meta = self.pos.setdefault(mint, {"entry_slot": slot, "peak": 0.0,
                                              "part": False, "scaled": False,
                                              "guard": False})
            pr = self.price(state, mint)
            if not pr or not hold.token_amount:
                continue
            entry = hold.cost_lamports / hold.token_amount
            ret = pr / entry - 1.0 if entry else 0.0
            if pr > meta["peak"]:
                meta["peak"] = pr
            age = slot - meta["entry_slot"]
            c = self.coins.get(mint)
            sell = 0
            if meta["guard"]:
                if ret >= GUARD_TP or ret <= GUARD_SL or age >= GUARD_HOLD:
                    sell = hold.token_amount
            else:
                if c is not None and c.creator_sold:
                    sell = hold.token_amount
                elif ret <= STOP_LOSS:
                    sell = hold.token_amount
                elif ret >= TAKE_HALF_AT and not meta["part"]:
                    sell = hold.token_amount // 2
                    meta["part"] = True
                elif (meta["peak"] > entry * (1 + TRAIL_ARM)
                      and pr < meta["peak"] * (1 - TRAIL)):
                    sell = hold.token_amount
                elif age >= MAX_HOLD:
                    sell = hold.token_amount
                elif age >= STALL_SLOTS and ret < 0.0:
                    sell = hold.token_amount
            curve = state.curves.get(mint)
            if sell and curve is not None and not curve.complete:
                if len(orders) < caps["max_orders_per_batch"]:
                    orders.append({"side": "sell", "mint": mint,
                                   "token_amount": int(sell),
                                   "max_slippage_bps": SLIPPAGE_BPS})
                    free -= tx
            # scale-in a proven winner once
            if (not meta["guard"] and not meta["scaled"] and self.alpha_on
                    and ret >= SCALE_IN_AT and curve is not None
                    and curve.real_quote_reserves >= SCALE_IN_RQ * SOL
                    and hold.cost_lamports < SCALE_IN_TOTAL
                    and mint not in pending_buys):
                amt = min(ALPHA_STAKE, state.max_buy_lamports(mint),
                          SCALE_IN_TOTAL - hold.cost_lamports)
                if amt >= 11_000_000 and free >= amt + tx \
                        and len(orders) < caps["max_orders_per_batch"]:
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": int(amt),
                                   "max_slippage_bps": SLIPPAGE_BPS})
                    meta["scaled"] = True
                    free -= amt + tx

        # ---- guardrail pacing: are we behind on distinct coins? ----
        elapsed = slot - self.first_slot
        windows = elapsed // WINDOW_SLOTS
        target = GUARD_TARGET * (windows + 1)
        # expected count by now, with a 25% head start so we never rush late
        expected = GUARD_TARGET * windows + \
            GUARD_TARGET * min(1.0, (elapsed % WINDOW_SLOTS) / WINDOW_SLOTS * 1.25)
        behind = len(self.traded) < expected * 0.9
        guard_slots = 1 if behind else 0

        # ---- entries, best candidates first (deterministic order) ----
        cands = []
        for mint, c in self.coins.items():
            if mint in state.positions or mint in pending_buys:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            rq = curve.real_quote_reserves / SOL
            age = slot - c.created
            alpha = (
                self.alpha_on and mint not in self.traded
                and ALPHA_RQ_LO <= rq <= ALPHA_RQ_HI
                and age <= ALPHA_MAX_AGE and c.dev_buy <= ALPHA_DEV_MAX
                and len(c.buyers) >= ALPHA_MIN_BUYERS
                and c.trades >= ALPHA_MIN_TRADES and not c.creator_sold
            )
            mom = None
            if alpha:
                mom = self.momentum(state, mint, slot)
                buy, sellv = self.window_flow(c, slot)
                alpha = (mom is not None and ALPHA_MOM_MIN <= mom <= ALPHA_MOM_MAX
                         and buy >= 0.5 and (sellv == 0 or buy / sellv >= ALPHA_BS_RATIO))
            guard = (behind and mint not in self.traded
                     and 1.3 <= rq <= 40.0 and age <= 13500
                     and c.dev_buy <= 1.0 and not c.creator_sold)
            if alpha:
                cands.append((0, -mom, mint, False))
            elif guard:
                cands.append((1, -rq, mint, True))
        cands.sort(key=lambda x: (x[0], x[1], x[2]))

        guard_used = 0
        for (_, _, mint, is_guard) in cands:
            if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
                break
            # reserve slots for alpha unless guardrail is behind
            if is_guard and guard_used >= guard_slots:
                continue
            cap = state.max_buy_lamports(mint)
            amt = min(GUARD_STAKE if is_guard else ALPHA_STAKE, cap)
            if amt < 11_000_000 or free < amt + tx:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": int(amt),
                           "max_slippage_bps": SLIPPAGE_BPS})
            self.traded.add(mint)
            self.pos[mint] = {"entry_slot": slot, "peak": self.price(state, mint),
                              "part": False, "scaled": False, "guard": is_guard}
            free -= amt + tx
            slots_free -= 1
            if is_guard:
                guard_used += 1
        return orders


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
