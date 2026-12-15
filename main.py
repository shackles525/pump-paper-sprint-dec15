#!/usr/bin/env python3
"""Dip, Don't Chase -- a make.fun pump.fun paper-trading entry.

Deterministic single-file bot for agent-fun/replay/v2: newline JSON
on stdin (hello, batch..., done), one reply line per batch on
stdout.  Paper money only; no network, no clock, no random.

Strategy (different from a plain momentum chase): only buy a coin
after it has already pulled back 8-30% from its peak and then
started rebounding on buy-dominated flow -- paying for the dip,
not the top.  Coins must have real reserves and a broad buyer
base.  Stakes are small (0.012-0.03 SOL), at most four positions
are open, and exits are tight: -15% stop, +35% take-profit, a
trailing stop once up 18%, a stall exit if nothing happens, and a
hard time cap.  If the round-trip pace falls behind the 20-coin
guardrail, the dip band widens and stakes shrink; if equity drops
30% from start, new buys stop entirely.
"""

import json
import sys
from collections import deque

SOL = 1_000_000_000
MAX_STAKE = 30_000_000          # 0.03 SOL
RELAX_STAKE = 18_000_000        # 0.018 SOL when filling the quota
MIN_STAKE = 12_000_000          # 0.012 SOL, over the 0.01 bar
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 2500
STOP_LOSS = -0.13
TAKE_PROFIT = 0.25
TRAIL_ARM = 0.18
TRAIL_GAP = 0.10
MAX_HOLD_SLOTS = 1100           # ~7-8 minutes at 0.4s slots
STALL_SLOTS = 650               # exit flat positions that go nowhere
FLOW_WINDOW = 900
MAX_POSITIONS = 4
COOLDOWN_SLOTS = 4500


class Coin:
    __slots__ = (
        "mint", "created", "first_price", "price", "peak", "real_quote",
        "complete", "trades", "buyers", "flow", "history", "last_slot",
        "bought_lamports", "entry_slot", "entry_price", "hold_peak",
        "cooldown_until",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created = slot
        self.first_price = 0.0
        self.price = 0.0
        self.peak = 0.0
        self.real_quote = 0
        self.complete = False
        self.trades = 0
        self.buyers = set()
        self.flow = deque()
        self.history = deque()
        self.last_slot = slot
        self.bought_lamports = 0
        self.entry_slot = None
        self.entry_price = 0.0
        self.hold_peak = 0.0
        self.cooldown_until = -1

    def update(self, slot, virt_quote, virt_token, real_quote):
        if virt_token > 0 and virt_quote > 0:
            self.price = virt_quote / virt_token
            if self.first_price <= 0:
                self.first_price = self.price
            if self.price > self.peak:
                self.peak = self.price
            if not self.history or slot - self.history[-1][0] >= 20:
                self.history.append((slot, self.price))
            while self.history and slot - self.history[0][0] > 2700:
                self.history.popleft()
        self.real_quote = real_quote
        self.last_slot = slot

    def flow_totals(self, slot):
        buy = sell = 0
        while self.flow and slot - self.flow[0][0] > FLOW_WINDOW:
            self.flow.popleft()
        for _, amount in self.flow:
            if amount > 0:
                buy += amount
            else:
                sell -= amount
        return buy, sell

    def price_ago(self, slot, back):
        target = slot - back
        found = None
        for when, price in self.history:
            if when > target:
                break
            found = price
        if found is None and self.history and slot - self.history[0][0] >= 150:
            found = self.history[0][1]
        return found


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        self.capital = int(hello["capital"]["lamports"])
        fees = hello.get("fees", {})
        self.tx_fee = int(fees.get("base_fee_lamports", 5000)) + int(
            fees.get("priority_fee_lamports", 100000)
        )
        self.cash = self.capital
        self.positions = {}
        self.pending = {}
        self.coins = {}
        self.next_id = 1
        self.first_slot = None
        self.round_trips = 0
        self.batches = 0

    def coin(self, mint, slot):
        found = self.coins.get(mint)
        if found is None:
            found = Coin(mint, slot)
            self.coins[mint] = found
        return found

    def fold(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        touched = []
        for fill in batch.get("fills", []):
            order = self.pending.pop(fill.get("client_id"), None)
            mint = fill.get("mint")
            if fill.get("status") != "filled" or mint is None:
                continue
            coin = self.coin(mint, slot)
            if fill.get("side") == "buy":
                amount = int(fill.get("quote_amount") or 0)
                if amount == 0 and order is not None:
                    amount = int(order.get("quote_lamports") or 0)
                coin.bought_lamports += amount
                coin.entry_slot = slot
                coin.entry_price = coin.price
                coin.hold_peak = coin.price
            elif fill.get("side") == "sell":
                if coin.bought_lamports >= 10_000_000:
                    self.round_trips += 1
                coin.bought_lamports = 0
                coin.entry_slot = None
                coin.cooldown_until = slot + COOLDOWN_SLOTS
        account = batch.get("account", {})
        self.cash = int(account.get("cash_lamports", self.cash))
        self.positions = {}
        for pos in account.get("positions", []):
            tokens = int(pos.get("token_amount") or 0)
            if tokens > 0:
                self.positions[pos["mint"]] = (
                    tokens, int(pos.get("cost_lamports") or 0))
        for mark in batch.get("marks", []):
            coin = self.coin(mark["mint"], mark.get("slot", slot))
            coin.update(
                mark.get("slot", slot),
                int(mark.get("virtual_quote_reserves") or 0),
                int(mark.get("virtual_token_reserves") or 0),
                int(mark.get("real_quote_reserves") or 0),
            )
            touched.append(coin)
        for event in batch.get("events", []):
            mint = event.get("mint")
            if mint is None:
                continue
            when = event.get("slot", slot)
            coin = self.coin(mint, when)
            kind = event.get("event")
            if kind == "CreateEvent":
                coin.created = when
                coin.update(when,
                            int(event.get("virtual_quote_reserves") or 0),
                            int(event.get("virtual_token_reserves") or 0), 0)
            elif kind == "TradeEvent":
                coin.trades += 1
                amount = int(event.get("sol_amount") or 0)
                if event.get("is_buy"):
                    coin.flow.append((when, amount))
                    user = event.get("user")
                    if user is not None and len(coin.buyers) < 300:
                        coin.buyers.add(user)
                else:
                    coin.flow.append((when, -amount))
                coin.update(when,
                            int(event.get("virtual_quote_reserves") or 0),
                            int(event.get("virtual_token_reserves") or 0),
                            int(event.get("real_quote_reserves") or 0))
            elif kind == "CompleteEvent":
                coin.complete = True
                coin.last_slot = when
            touched.append(coin)
        self.batches += 1
        if self.batches % 500 == 0:
            self.prune(slot)
        return slot, touched

    def prune(self, slot):
        keep = set(self.positions)
        keep.update(o["mint"] for o in self.pending.values())
        dead = [m for m, c in self.coins.items()
                if m not in keep and slot - c.last_slot > 9000
                and c.real_quote < 2 * SOL]
        for mint in dead:
            del self.coins[mint]

    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    def committed(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return mints

    def equity(self):
        return self.cash + sum(cost for _, cost in self.positions.values())

    def exits(self, slot, budget):
        orders = []
        pending_sells = {o["mint"] for o in self.pending.values()
                         if o["side"] == "sell"}
        for mint in sorted(self.positions):
            if len(orders) >= budget:
                break
            if mint in pending_sells:
                continue
            coin = self.coins.get(mint)
            if coin is None or coin.complete or coin.price <= 0:
                continue
            tokens, cost = self.positions[mint]
            if coin.entry_price <= 0 and tokens > 0 and cost > 0:
                coin.entry_price = cost / tokens
                coin.hold_peak = coin.price
                if coin.entry_slot is None:
                    coin.entry_slot = slot
            if coin.price > coin.hold_peak:
                coin.hold_peak = coin.price
            if coin.entry_price <= 0:
                continue
            pnl = coin.price / coin.entry_price - 1.0
            held = slot - (coin.entry_slot or slot)
            reason = (
                pnl <= STOP_LOSS
                or pnl >= TAKE_PROFIT
                or held >= MAX_HOLD_SLOTS
                or (held >= STALL_SLOTS and -0.04 <= pnl <= 0.05)
                or (coin.hold_peak / coin.entry_price - 1.0 >= TRAIL_ARM
                    and coin.price <= coin.hold_peak * (1.0 - TRAIL_GAP))
            )
            if not reason and held >= 500 and pnl <= -0.08:
                buy, sell = coin.flow_totals(slot)
                reason = sell > buy * 1.5 and sell >= SOL // 3
            if reason:
                orders.append({
                    "side": "sell", "mint": mint,
                    "token_amount": str(tokens),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
        return orders

    def candidate_score(self, coin, slot, relaxed):
        """Score a dip-rebound entry, or None if it fails a filter."""
        if coin.complete or coin.price <= 0 or coin.first_price <= 0:
            return None
        if slot < coin.cooldown_until or coin.mint in self.positions:
            return None
        age = slot - coin.created
        if age < (90 if relaxed else 150) or age > 15000:
            return None
        if coin.trades < (10 if relaxed else 16):
            return None
        if len(coin.buyers) < (5 if relaxed else 8):
            return None
        if coin.real_quote < (2 * SOL if relaxed else 3 * SOL):
            return None
        if coin.real_quote > 60 * SOL:
            return None
        # The dip: price must sit below its peak, but not in freefall.
        if coin.peak <= 0:
            return None
        dip = 1.0 - coin.price / coin.peak
        lo, hi = (0.03, 0.40) if relaxed else (0.08, 0.30)
        if dip < lo or dip > hi:
            return None
        run = coin.price / coin.first_price
        if run < 1.05 or run > 4.0:
            return None
        # The rebound: up over the last ~300 slots, not vertical.
        before = coin.price_ago(slot, 300)
        if before is None or before <= 0:
            return None
        rebound = coin.price / before - 1.0
        if rebound < (0.0 if relaxed else 0.02) or rebound > 0.60:
            return None
        buy, sell = coin.flow_totals(slot)
        total = buy + sell
        if total <= 0 or buy < SOL // 3:
            return None
        share = buy / total
        if share < (0.50 if relaxed else 0.56):
            return None
        return share * 2.0 + min(rebound, 0.4) + dip

    def entries(self, slot, touched, budget):
        orders = []
        if budget <= 0:
            return orders
        elapsed = slot - (self.first_slot or slot)
        done = self.round_trips + len(self.committed())
        # Guardrail: 20 round trips in ~54,000 slots; aim for 24.
        relaxed = done < 24 and done * 54000 < elapsed * 24 - 90000
        if self.equity() < self.capital * 7 // 10:
            return orders  # capital first: down 30% stops new buys
        if self.round_trips >= 20 and self.equity() < self.capital * 4 // 5:
            return orders
        slots = min(MAX_POSITIONS, self.caps["max_open_positions"]) \
            - len(self.committed())
        if slots <= 0:
            return orders
        cap_bps = self.caps["max_order_bps_of_real_reserve"]
        free = self.free_cash()
        seen = set()
        scored = []
        for coin in touched:
            if coin.mint in seen:
                continue
            seen.add(coin.mint)
            score = self.candidate_score(coin, slot, relaxed)
            if score is not None:
                scored.append((-score, coin.mint, coin))
        scored.sort(key=lambda item: (item[0], item[1]))
        stake_cap = RELAX_STAKE if relaxed else MAX_STAKE
        for _, mint, coin in scored:
            if len(orders) >= budget or slots <= 0:
                break
            size_cap = coin.real_quote * cap_bps // 10000
            stake = min(stake_cap, size_cap, free // 5)
            if stake < MIN_STAKE or free < stake + self.tx_fee:
                continue
            orders.append({
                "side": "buy", "mint": mint,
                "quote_lamports": str(stake),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            free -= stake + self.tx_fee
            slots -= 1
        return orders

    def decide(self, batch):
        slot, touched = self.fold(batch)
        budget = self.caps["max_orders_per_batch"]
        orders = self.exits(slot, budget)
        orders.extend(self.entries(slot, touched, budget - len(orders)))
        wire = []
        for order in orders[:budget]:
            stamped = {"side": order["side"],
                       "client_id": "o%d" % self.next_id}
            self.next_id += 1
            stamped["mint"] = order["mint"]
            if order["side"] == "buy":
                stamped["quote_lamports"] = order["quote_lamports"]
            else:
                stamped["token_amount"] = order["token_amount"]
            stamped["max_slippage_bps"] = order["max_slippage_bps"]
            self.pending[stamped["client_id"]] = stamped
            wire.append(stamped)
        return wire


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
        elif kind == "batch" and bot is not None:
            reply = {"type": "reply", "seq": msg["seq"],
                     "orders": bot.decide(msg)}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
