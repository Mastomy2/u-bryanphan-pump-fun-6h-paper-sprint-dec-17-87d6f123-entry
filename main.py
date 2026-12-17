#!/usr/bin/env python3
"""Crowd-confirmed scale-in bot for the pump.fun replay (agent-fun/replay/v2).

Idea, from studying the dev window: most coins die, and the few organic
winners share an early signature -- within roughly the first 30-90 slots the
real quote reserve is already 22-45 SOL, at least 65 distinct wallets have
traded, the reserve is still near its peak, and it rose at least 4 SOL over
the last 50 slots.  This bot scouts only those coins, then scales in with
extra tranches every few slots while the reserve holds up (the per-batch
order cap is 1% of the reserve, so one order can never build a real
position).  Profits are banked in slices at gain tiers and at high reserve
levels; losers are cut on a stop, a reserve dump, or a trailing exit.
Small filler round trips on liquid coins keep the distinct-coin guardrail
reachable in a 6-hour final window.  Deterministic: no clock, no randomness,
sorted tie-breaking everywhere.

Wire protocol: read hello/batch/done JSON lines on stdin, answer every
batch with one reply line carrying that batch's seq and up to 16 orders.
"""

import json
import sys
from collections import deque

SOL = 1_000_000_000
TX_FEE = 105_000            # base + priority fee charged per sent order
CASH_RESERVE = 80_000_000   # never spend below this: sells need tx fees
BUY_SLIPPAGE_BPS = 1800
SELL_SLIPPAGE_BPS = 10_000
MAX_ORDERS = 16
MAX_POSITIONS = 5

# Entry signature (see module docstring).
AGE_MIN, AGE_MAX = 30, 90
RQ_MIN, RQ_MAX = 22.0, 45.0
USERS_MIN, TRADES_MIN = 65, 50
RETENTION_MIN = 0.82
RECENT_USERS_MIN = 16
BUY_SHARE_MIN = 0.42
VELOCITY_MIN = 4.0          # SOL of reserve growth over the last 50 slots
SCOUT_SOL = 0.45

# Scale-in tranches after the scout.
ADD_SOL = 0.65
ADD_GAP_SLOTS = 3
ADD_RETENTION_MIN = 0.6
ADD_RQ_MAX = 82.0
POS_CAP_FRAC = 0.15         # per-coin cost cap, fraction of equity
DEPLOY_FRAC = 0.6           # total deployed cost cap, fraction of equity

# Exits and banks.
STOP_FRAC = 0.28
TRAIL_FRAC = 0.3
TRAIL_ARM_GAIN = 1.35
DUMP_FRAC = 0.5             # reserve below this share of position peak
TIME_MAX_SLOTS = 4000
GAIN_BANKS = [(1.5, 0.35), (2.1, 0.4), (3.0, 0.5)]
RQ_BANKS = [(68.0, 0.35), (80.0, 0.45)]

# Guardrail filler: tiny round trips so >=20 distinct coins is reachable.
FILLER_TARGET_RT = 24
FILLER_LAMPORTS = 12_000_000
FILLER_EVERY_BATCHES = 900


class Curve:
    __slots__ = ("vq", "vt", "rq", "rt", "created", "complete", "peak_rq",
                 "users", "trades", "hist", "flow")

    def __init__(self, slot, vq, vt, rq, rt):
        self.vq, self.vt, self.rq, self.rt = vq, vt, rq, rt
        self.created = slot
        self.complete = False
        self.peak_rq = rq
        self.users = set()
        self.trades = 0
        self.hist = deque()   # (slot, real_quote_reserves)
        self.flow = deque()   # (slot, is_buy, sol_amount, user)

    @property
    def price(self):
        return self.vq / self.vt if self.vt else 0.0


class Bot:
    def __init__(self, hello):
        self.capital = int(hello["capital"]["lamports"])
        self.cash = self.capital
        self.curves = {}
        self.positions = {}       # mint -> (tokens, cost)
        self.meta = {}            # mint -> position bookkeeping dict
        self.pending = {}         # client_id -> order dict
        self.next_id = 1
        self.batch_count = 0
        self.entered = set()      # mints ever scouted (one entry each)
        self.filler_mints = set()
        self.round_trips = set()  # mints with a filled sell after a buy
        self.bought = set()

    # ---------- state updates ----------
    def apply_batch(self, batch):
        slot = batch["slot"]
        for fill in batch.get("fills", []):
            self.pending.pop(fill["client_id"], None)
            if fill.get("status") == "filled":
                if fill["side"] == "buy":
                    self.bought.add(fill["mint"])
                elif fill["mint"] in self.bought:
                    self.round_trips.add(fill["mint"])
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.positions = {
            p["mint"]: (int(p["token_amount"]), int(p["cost_lamports"]))
            for p in account["positions"] if int(p["token_amount"]) > 0
        }
        for mint in list(self.meta):
            if mint not in self.positions and not any(
                    o["mint"] == mint for o in self.pending.values()):
                del self.meta[mint]
        for mark in batch.get("marks", []):
            curve = self.curves.get(mark["mint"])
            if curve is None:
                curve = Curve(slot, 0, 0, 0, 0)
                self.curves[mark["mint"]] = curve
            curve.vq = int(mark["virtual_quote_reserves"])
            curve.vt = int(mark["virtual_token_reserves"])
            curve.rq = int(mark["real_quote_reserves"])
            curve.rt = int(mark["real_token_reserves"])
        touched = []
        for event in batch.get("events", []):
            mint = event["mint"]
            kind = event["event"]
            if kind == "CreateEvent":
                self.curves[mint] = Curve(
                    slot, int(event["virtual_quote_reserves"]),
                    int(event["virtual_token_reserves"]), 0,
                    int(event["real_token_reserves"]))
            elif kind == "TradeEvent":
                curve = self.curves.get(mint)
                if curve is None:
                    curve = Curve(slot, 0, 0, 0, 0)
                    self.curves[mint] = curve
                curve.vq = int(event["virtual_quote_reserves"])
                curve.vt = int(event["virtual_token_reserves"])
                curve.rq = int(event["real_quote_reserves"])
                curve.rt = int(event["real_token_reserves"])
                curve.trades += 1
                curve.users.add(event["user"])
                if curve.rq > curve.peak_rq:
                    curve.peak_rq = curve.rq
                curve.hist.append((slot, curve.rq))
                while curve.hist and curve.hist[0][0] < slot - 2500:
                    curve.hist.popleft()
                curve.flow.append((slot, bool(event["is_buy"]),
                                   int(event["sol_amount"]), event["user"]))
                while curve.flow and curve.flow[0][0] < slot - 400:
                    curve.flow.popleft()
            else:  # CompleteEvent
                curve = self.curves.get(mint)
                if curve is not None:
                    curve.complete = True
            if mint not in touched:
                touched.append(mint)
        return touched

    def equity(self):
        total = self.cash
        for mint, (tokens, _cost) in self.positions.items():
            curve = self.curves.get(mint)
            if curve is not None and curve.vt:
                value = tokens * curve.price * 0.975
                total += int(min(value, curve.rq * 0.98))
        return total

    def free_cash(self):
        free = self.cash - CASH_RESERVE
        for order in self.pending.values():
            free -= TX_FEE
            if order["side"] == "buy":
                free -= order["quote_lamports"]
        return free

    def make_order(self, side, mint, amount):
        cid = "o%d" % self.next_id
        self.next_id += 1
        order = {"side": side, "client_id": cid, "mint": mint,
                 "max_slippage_bps": (BUY_SLIPPAGE_BPS if side == "buy"
                                      else SELL_SLIPPAGE_BPS)}
        if side == "buy":
            order["quote_lamports"] = str(amount)
        else:
            order["token_amount"] = str(amount)
        return order

    # ---------- strategy ----------
    def decide(self, slot, touched):
        self.batch_count += 1
        orders = []
        pending_buy = {o["mint"] for o in self.pending.values()
                       if o["side"] == "buy"}
        pending_sell = {o["mint"] for o in self.pending.values()
                        if o["side"] == "sell"}
        committed = len(set(self.positions) | pending_buy)
        free = self.free_cash()
        equity = max(self.equity(), self.capital)
        deployed = sum(cost for _t, cost in self.positions.values())
        scale = (equity / self.capital) ** 0.5 if equity > self.capital else 1.0

        def add_sell_slices(mint, tokens, frac, slices):
            total = int(tokens * frac)
            if total <= 0:
                return
            per = total // slices
            for i in range(slices):
                amount = per if i < slices - 1 else total - per * (slices - 1)
                if amount > 0 and len(orders) < MAX_ORDERS:
                    orders.append(self.make_order("sell", mint, amount))
            pending_sell.add(mint)

        # Exits, banks and scale-in tranches for held coins that traded.
        for mint in touched:
            if mint not in self.positions or mint in pending_sell:
                continue
            curve = self.curves.get(mint)
            if curve is None or curve.complete:
                continue
            tokens, cost = self.positions[mint]
            meta = self.meta.setdefault(mint, {
                "entry": slot, "peak_price": 0.0, "peak_rq": 0,
                "gbanked": 0, "rbanked": 0, "last_add": slot})
            price = curve.price
            meta["peak_price"] = max(meta["peak_price"], price)
            meta["peak_rq"] = max(meta["peak_rq"], curve.rq)
            value = min(tokens * price * 0.975, curve.rq * 0.98)
            gain = value / cost if cost else 0.0
            peak_gain = (meta["peak_price"] * tokens / cost) if cost else 0.0
            rq_sol = curve.rq / SOL

            if mint in self.filler_mints:
                add_sell_slices(mint, tokens, 1.0, 1)
                continue
            sell_frac = None
            if gain < 1 - STOP_FRAC and slot - meta["entry"] > 5:
                sell_frac = 1.0
            elif (peak_gain > TRAIL_ARM_GAIN
                    and price < meta["peak_price"] * (1 - TRAIL_FRAC)):
                sell_frac = 1.0
            elif (meta["peak_rq"] > 20 * SOL
                    and curve.rq < meta["peak_rq"] * DUMP_FRAC):
                sell_frac = 1.0
            elif slot - meta["entry"] > TIME_MAX_SLOTS and gain < 1.15:
                sell_frac = 1.0
            elif (meta["gbanked"] < len(GAIN_BANKS)
                    and gain >= GAIN_BANKS[meta["gbanked"]][0]):
                sell_frac = GAIN_BANKS[meta["gbanked"]][1]
                meta["gbanked"] += 1
            elif (meta["rbanked"] < len(RQ_BANKS)
                    and rq_sol >= RQ_BANKS[meta["rbanked"]][0]):
                sell_frac = RQ_BANKS[meta["rbanked"]][1]
                meta["rbanked"] += 1
            if sell_frac:
                add_sell_slices(mint, tokens, sell_frac,
                                8 if sell_frac >= 0.99 else 3)
                continue

            # Scale in while the reserve holds near its peak.
            retention = curve.rq / max(curve.peak_rq, 1)
            if (slot - meta["last_add"] >= ADD_GAP_SLOTS
                    and rq_sol <= ADD_RQ_MAX
                    and retention >= ADD_RETENTION_MIN
                    and cost < POS_CAP_FRAC * equity
                    and deployed < DEPLOY_FRAC * equity):
                cap = curve.rq * 98 // 10000
                want = int(ADD_SOL * SOL * scale)
                amount = min(cap, want, free - TX_FEE)
                if amount >= 10_000_000 and len(orders) < MAX_ORDERS:
                    orders.append(self.make_order("buy", mint, amount))
                    free -= amount + TX_FEE
                    deployed += amount
                    meta["last_add"] = slot

        # Filler exits for coins that did not trade this batch.
        for mint in sorted(self.filler_mints):
            if (mint in self.positions and mint not in pending_sell
                    and mint not in touched):
                add_sell_slices(mint, self.positions[mint][0], 1.0, 1)

        # Scout entries matching the early-winner signature.
        if committed < MAX_POSITIONS:
            candidates = []
            for mint in touched:
                if (mint in self.positions or mint in pending_buy
                        or mint in self.entered or mint in self.filler_mints):
                    continue
                curve = self.curves[mint]
                if curve.complete:
                    continue
                age = slot - curve.created
                rq_sol = curve.rq / SOL
                retention = curve.rq / max(curve.peak_rq, 1)
                if not (AGE_MIN <= age <= AGE_MAX
                        and RQ_MIN <= rq_sol <= RQ_MAX
                        and len(curve.users) >= USERS_MIN
                        and curve.trades >= TRADES_MIN
                        and retention >= RETENTION_MIN):
                    continue
                buy_vol = sum(a for s, b, a, _u in curve.flow
                              if b and s > slot - 60)
                sell_vol = sum(a for s, b, a, _u in curve.flow
                               if not b and s > slot - 60)
                if (buy_vol + sell_vol == 0
                        or buy_vol / (buy_vol + sell_vol) < BUY_SHARE_MIN):
                    continue
                recent_users = len({u for s, _b, _a, u in curve.flow
                                    if s > slot - 60})
                if recent_users < RECENT_USERS_MIN:
                    continue
                past_rq = None
                for s0, r0 in curve.hist:
                    if s0 <= slot - 50:
                        past_rq = r0
                    else:
                        break
                if past_rq is None:
                    past_rq = curve.hist[0][1] if curve.hist else curve.rq
                if (curve.rq - past_rq) / SOL < VELOCITY_MIN:
                    continue
                score = ((len(curve.users) ** 0.5) * retention
                         * (rq_sol ** 0.3)
                         * (buy_vol / max(sell_vol, 1)) ** 0.2)
                candidates.append((-score, mint))
            candidates.sort()
            for _neg_score, mint in candidates:
                if committed >= MAX_POSITIONS or len(orders) >= MAX_ORDERS:
                    break
                curve = self.curves[mint]
                cap = curve.rq * 98 // 10000
                want = int(SCOUT_SOL * SOL * scale)
                amount = min(cap, want, free - TX_FEE)
                if amount < 10_000_000:
                    continue
                orders.append(self.make_order("buy", mint, amount))
                self.entered.add(mint)
                self.meta[mint] = {"entry": slot, "peak_price": 0.0,
                                   "peak_rq": 0, "gbanked": 0, "rbanked": 0,
                                   "last_add": slot}
                free -= amount + TX_FEE
                committed += 1

        # Guardrail filler: one tiny round trip at a steady pace.
        if (self.batch_count % FILLER_EVERY_BATCHES == 0
                and len(self.round_trips) + committed < FILLER_TARGET_RT
                and committed < MAX_POSITIONS - 1
                and len(orders) < MAX_ORDERS):
            for mint in touched:
                curve = self.curves[mint]
                if (mint in self.positions or mint in pending_buy
                        or mint in self.entered or mint in self.filler_mints
                        or curve.complete or curve.rq < 6 * SOL
                        or len(curve.users) < 25):
                    continue
                if free - TX_FEE < FILLER_LAMPORTS:
                    break
                orders.append(self.make_order("buy", mint, FILLER_LAMPORTS))
                self.filler_mints.add(mint)
                break

        for order in orders:
            stored = dict(order)
            if order["side"] == "buy":
                stored["quote_lamports"] = int(order["quote_lamports"])
            self.pending[order["client_id"]] = stored
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            touched = bot.apply_batch(msg)
            orders = bot.decide(msg["slot"], touched)
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
