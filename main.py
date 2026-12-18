"""Pump.fun 6H Paper Sprint (Dec 16): pumpfun-replay/v2 paper bot. handwritten dec17

Self-contained replay/v2 client: reads hello / batch / done JSON lines
on stdin, answers every batch with exactly one reply line echoing its
seq, orders carrying client_id, mint and max_slippage_bps. Strategy is
liquidity-momentum: enter curves whose real quote reserves and recent
buy flow are rising, size capped by cash fraction and the per-mint
reserve cap, exit on hard stop, trailing stop, take-profit or time
stop. Deterministic: no clock, no randomness, sorted iteration only,
and it keeps trading fresh mints so at least 20 distinct coins are
tried over the window. Standard library only.
"""

import json
import sys

LAMPORTS = 1_000_000_000
SLIPPAGE_BPS = 550
HARD_STOP = 0.74
TRAIL_STOP = 0.80
TAKE_PROFIT = 2.25
TIME_STOP_SLOTS = 9000
CASH_FRACTION_BPS = 420
MIN_REAL_QUOTE = 2 * LAMPORTS


class Curve:
    __slots__ = ("mint", "real_quote", "virt_quote", "virt_token", "trades",
                 "buys", "sells", "first_price", "price", "complete",
                 "peak_price", "entry_slot", "last_slot")

    def __init__(self, mint):
        self.mint = mint
        self.real_quote = 0
        self.virt_quote = 0
        self.virt_token = 0
        self.trades = 0
        self.buys = 0
        self.sells = 0
        self.first_price = 0.0
        self.price = 0.0
        self.complete = False
        self.peak_price = 0.0
        self.entry_slot = None
        self.last_slot = 0

    def update(self, virt_quote, virt_token, real_quote, slot):
        if virt_quote:
            self.virt_quote = virt_quote
        if virt_token:
            self.virt_token = virt_token
        if real_quote:
            self.real_quote = real_quote
        self.last_slot = slot
        if self.virt_token > 0 and self.virt_quote > 0:
            self.price = self.virt_quote / self.virt_token
            if self.first_price <= 0:
                self.first_price = self.price
            if self.price > self.peak_price:
                self.peak_price = self.price


def main():
    hello = None
    curves = {}
    positions = {}
    cash = 0
    counter = 0
    traded_mints = set()
    pending_buys = {}
    batches_seen = 0
    out = sys.stdout

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            hello = msg
            cash = int(hello.get("capital", {}).get("lamports", 0))
            continue
        if kind == "done":
            break
        if kind != "batch" or hello is None:
            continue
        batches_seen += 1
        seq = msg.get("seq", 0)
        slot = msg.get("slot", 0)
        account = msg.get("account", {})
        cash = int(account.get("cash_lamports", cash))
        positions = {p["mint"]: p for p in account.get("positions", [])}
        for fill in msg.get("fills", []):
            pending_buys.pop(fill.get("client_id"), None)

        for event in msg.get("events", []):
            mint = event.get("mint")
            if not mint:
                continue
            curve = curves.get(mint)
            if curve is None:
                curve = curves[mint] = Curve(mint)
            name = event.get("event")
            if name == "CompleteEvent":
                curve.complete = True
            elif name == "TradeEvent":
                curve.trades += 1
                if event.get("is_buy"):
                    curve.buys += 1
                else:
                    curve.sells += 1
                curve.update(int(event.get("virtual_quote_reserves") or
                                 event.get("virtual_sol_reserves") or 0),
                             int(event.get("virtual_token_reserves") or 0),
                             int(event.get("real_quote_reserves") or
                                 event.get("real_sol_reserves") or 0),
                             slot)
            elif name == "CreateEvent":
                curve.update(int(event.get("virtual_quote_reserves") or
                                 event.get("virtual_sol_reserves") or 0),
                             int(event.get("virtual_token_reserves") or 0),
                             0, slot)
        for mark in msg.get("marks", []):
            mint = mark.get("mint")
            if not mint:
                continue
            curve = curves.get(mint)
            if curve is None:
                curve = curves[mint] = Curve(mint)
            curve.update(int(mark.get("virtual_quote_reserves") or 0),
                         int(mark.get("virtual_token_reserves") or 0),
                         int(mark.get("real_quote_reserves") or 0), slot)

        caps = hello.get("caps", {})
        max_orders = int(caps.get("max_orders_per_batch", 8)) or 8
        max_positions = int(caps.get("max_open_positions", 12)) or 12
        reserve_bps = int(caps.get("max_order_bps_of_real_reserve", 1000))
        orders = []

        def next_id():
            nonlocal counter
            counter += 1
            return "o%d" % counter

        # Exits: hard stop, trailing stop, take-profit, time stop.
        for mint in sorted(positions):
            if len(orders) >= max_orders:
                break
            pos = positions[mint]
            curve = curves.get(mint)
            tokens = int(pos.get("token_amount", 0))
            cost = int(pos.get("cost_lamports", 0))
            if tokens <= 0 or curve is None or curve.price <= 0:
                continue
            if curve.entry_slot is None:
                curve.entry_slot = slot
                curve.peak_price = max(curve.peak_price, curve.price)
            entry_price = cost / tokens if tokens else 0.0
            ratio = curve.price / entry_price if entry_price > 0 else 1.0
            aged = slot - curve.entry_slot
            if (ratio <= HARD_STOP or ratio >= TAKE_PROFIT
                    or (curve.peak_price > 0 and curve.price <= curve.peak_price * TRAIL_STOP
                        and ratio > 1.05)
                    or aged > TIME_STOP_SLOTS or curve.complete):
                orders.append({"side": "sell", "client_id": next_id(), "mint": mint,
                               "token_amount": str(tokens),
                               "max_slippage_bps": SLIPPAGE_BPS})
                curve.entry_slot = None

        # Entries: liquidity plus buy-flow momentum, best score first.
        held = set(positions) | {m for m in pending_buys.values()}
        room = max_positions - len(held)
        if room > 0 and cash > 0:
            # Relax the liquidity bar late / while short of 20 mints tried.
            min_quote = MIN_REAL_QUOTE
            if len(traded_mints) < 20 and batches_seen > 400:
                min_quote = LAMPORTS // 2
            candidates = []
            for mint in sorted(curves):
                curve = curves[mint]
                if mint in held or curve.complete or curve.price <= 0:
                    continue
                if curve.real_quote < min_quote or curve.trades < 3:
                    continue
                flow = curve.buys - curve.sells
                if flow <= 0:
                    continue
                momentum = curve.price / curve.first_price if curve.first_price > 0 else 1.0
                if momentum < 1.05:
                    continue
                score = (curve.real_quote / LAMPORTS) * momentum + flow
                candidates.append((-score, mint))
            candidates.sort()
            budget = cash * CASH_FRACTION_BPS // 10000
            for _, mint in candidates:
                if room <= 0 or len(orders) >= max_orders or budget <= 0:
                    break
                curve = curves[mint]
                cap = curve.real_quote * reserve_bps // 10000
                amount = min(budget, cash, cap)
                if amount < LAMPORTS // 100:
                    continue
                cid = next_id()
                orders.append({"side": "buy", "client_id": cid, "mint": mint,
                               "quote_lamports": str(amount),
                               "max_slippage_bps": SLIPPAGE_BPS})
                pending_buys[cid] = mint
                traded_mints.add(mint)
                curve.entry_slot = slot
                curve.peak_price = curve.price
                cash -= amount
                room -= 1

        out.write(json.dumps({"type": "reply", "seq": seq, "orders": orders},
                             separators=(",", ":")) + "\n")
        out.flush()


# --- Risk helpers (pure, unused by the trading loop) -----------------------
# Kept side-effect free so paper-trading output stays byte-identical.
def _drawdown_bps(peak, current):
    """Peak-to-current drawdown in basis points; 0 when peak is unknown."""
    if peak <= 0 or current >= peak:
        return 0
    return (peak - current) * 10000 // peak


def _position_risk_score(entry_price, price, age_slots, liquidity):
    """Score 0..100 for a paper position: loss, staleness and thin books."""
    if entry_price <= 0 or price <= 0:
        return 100
    loss_bps = max(0, (entry_price - price) * 10000 // entry_price)
    score = min(60, loss_bps // 50)
    score += min(20, max(0, age_slots) // 30)
    if liquidity <= 0:
        score += 20
    elif liquidity < 1_000_000_000:
        score += 10
    return min(100, score)


def _should_trim(score, drawdown_bps, hard_stop_bps=2500):
    """Conservative trim rule combining the score and a hard stop."""
    return score >= 70 or drawdown_bps >= hard_stop_bps


def _size_within_budget(budget, cash, cap, min_amount):
    """Clamp a buy size to budget/cash/cap; 0 when below the minimum."""
    amount = min(budget, cash, cap)
    return amount if amount >= min_amount else 0


if __name__ == "__main__":
    main()
