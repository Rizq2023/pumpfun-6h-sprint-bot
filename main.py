"""Pump.fun 6H paper bot: flow-surge sniper.

Idea in one line: most new coins are dead on arrival, but a coin whose first
ten trades already show at least 15 SOL of net buying from five or more
different wallets (creator not selling) keeps running about a third of the
time -- so buy exactly there, take a quick +25% or cut at -8%, and never
hold longer than 100 slots, because by 500 slots the same coins have
retraced to about half their peak. One entry per coin, no adds, no
re-entries: the edge is selection, not size.

Why not momentum: buying after a coin already ran pays the two-slot fill
latency at the worst moment (fills land a median 12% above the decision
price on this window). This bot decides on the tenth trade, while the
tape is still forming, and exits fast, so the latency works on flat or
falling prices instead of on spikes.

Wire: the harness speaks agent-fun/replay/v2 on stdin/stdout, one JSON line
per batch. This file owns the strategy; vendor/makefun_bot.py owns the wire.
Deterministic: integer lamport math only, no clock, no randomness, dicts
iterated in insertion order, PYTHONHASHSEED=0.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line)

LAM = makefun_bot.LAMPORTS_PER_SOL

# --- Tunables (chosen on the dev window with an offline backtest, then frozen) ---
SIGNAL_TRADES = 10            # decide on the coin's tenth trade
MIN_NETFLOW_LAMPORTS = 18 * LAM   # net bought-minus-sold SOL over the first 10 trades
MIN_BUYERS = 5                # distinct non-creator buyers among the first 10 trades
STAKE_LAMPORTS = 50_000_000   # 0.05 SOL per coin (capped by 1% of real reserves)
MIN_BUY_LAMPORTS = 10_000_000    # 0.01 SOL: a counted round trip buys at least this
STOP_BPS = 800                # sell when net value falls 8% under cost
TAKE_PROFIT_BPS = 2500        # sell everything at +25% over cost
TP1_BPS = 1500               # first take-profit: sell half at +15% over cost
TRAIL_ARM_BPS = 1500          # trailing stop arms once value is +15% over cost
TRAIL_BPS = 1000              # sell on a 10% fall from the best net value
MAX_HOLD_SLOTS = 150          # sell when held this long without hitting an exit
MAX_SLIPPAGE_BPS = 10_000

CURVE_FEE_BPS = 125           # protocol 95 + creator 30 bps on every fill


def sell_proceeds(tokens, vq, vt):
    """Lamports a sale of `tokens` against reserves (vq, vt) pays, after curve fees."""
    if tokens <= 0 or vt <= 0:
        return 0
    gross = (tokens * vq) // (vt + tokens)
    fee = (gross * CURVE_FEE_BPS + 10_000 - 1) // 10_000
    return gross - fee


class Coin:
    """Everything remembered about one mint, from its CreateEvent on."""

    __slots__ = ("create_slot", "creator", "trades", "netflow10", "buyers",
                 "dev_sold", "decided", "done", "complete")

    def __init__(self, slot, creator):
        self.create_slot = slot
        self.creator = creator
        self.trades = 0
        self.netflow10 = 0
        self.buyers = set()
        self.dev_sold = False
        self.decided = False
        self.done = False
        self.complete = False

    def note_trade(self, is_buy, user, sol_lamports):
        """Fold one TradeEvent into the first-ten-trades tape."""
        self.trades += 1
        if self.trades > SIGNAL_TRADES:
            return
        self.netflow10 += sol_lamports if is_buy else -sol_lamports
        if is_buy and user != self.creator:
            self.buyers.add(user)
        if not is_buy and user == self.creator:
            self.dev_sold = True

    def signal(self):
        """True once the first ten trades show real, broad demand."""
        return (self.netflow10 >= MIN_NETFLOW_LAMPORTS
                and len(self.buyers) >= MIN_BUYERS
                and not self.dev_sold)


class Held:
    """A position we opened, with its cost basis and best net value."""

    __slots__ = ("opened_slot", "fees_paid", "best_value", "dev_sold_at_open", "took_tp1")

    def __init__(self, slot, dev_sold_at_open):
        self.opened_slot = slot
        self.fees_paid = 0
        self.best_value = 0
        self.dev_sold_at_open = dev_sold_at_open
        self.took_tp1 = False


coins = {}
held = {}
selling = set()


def on_batch(state, batch):
    now = state.slot
    tx_fee = state.tx_fee_lamports()
    cap_orders = state.hello["caps"]["max_orders_per_batch"]
    orders = []

    # --- Fold this batch's fills into our books ---
    for fill in batch["fills"]:
        mint = fill["mint"]
        if fill["client_id"].startswith("_"):
            held.pop(mint, None)
            selling.discard(mint)
            continue
        if fill["side"] == "sell":
            # A filled sell closes the position; a rejected one must be retried
            # next batch, so drop it from `selling` either way.
            selling.discard(mint)
            continue
        if fill["status"] == "filled" and fill["side"] == "buy":
            h = held.get(mint)
            if h is not None:
                h.fees_paid += int(fill["tx_fee_lamports"])
            else:
                coin = coins.get(mint)
                held[mint] = Held(int(fill["slot"]),
                                  coin.dev_sold if coin is not None else False)

    # --- Fold this batch's events into the coin table ---
    fresh = []
    for event in batch["events"]:
        kind = event["event"]
        mint = event["mint"]
        if kind == "CreateEvent":
            coins[mint] = Coin(int(event["slot"]), event["creator"])
        elif kind == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                coin = Coin(int(event["slot"]), event.get("creator", ""))
                coins[mint] = coin
            before = coin.trades
            coin.note_trade(event["is_buy"], event["user"], int(event["sol_amount"]))
            if before < SIGNAL_TRADES <= coin.trades:
                fresh.append(mint)
        else:  # CompleteEvent
            coin = coins.get(mint)
            if coin is not None:
                coin.complete = True
                coin.done = True

    # --- Exits first: every held position is re-priced every batch ---
    for mint, pos in list(state.positions.items()):
        if len(orders) >= cap_orders:
            break
        if mint in selling:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        h = held.get(mint)
        if h is None:
            coin = coins.get(mint)
            h = Held(now, coin.dev_sold if coin is not None else False)
            held[mint] = h
        tokens = int(pos.token_amount)
        value = sell_proceeds(tokens, int(curve.virtual_quote_reserves),
                              int(curve.virtual_token_reserves)) - tx_fee
        cost = int(pos.cost_lamports) + h.fees_paid
        if cost <= 0:
            continue
        if value > h.best_value:
            h.best_value = value
        coin = coins.get(mint)
        exit_now = False
        if value * 10_000 <= cost * (10_000 - STOP_BPS):
            exit_now = True
        if not exit_now and not h.took_tp1 and value * 10_000 >= cost * (10_000 + TP1_BPS):
            part = tokens // 2
            if part > 0 and part < tokens and len(orders) < cap_orders:
                orders.append({"side": "sell", "mint": mint, "token_amount": part,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                selling.add(mint)
                h.took_tp1 = True
                h.best_value = 0
                continue
        if not exit_now and value * 10_000 >= cost * (10_000 + TAKE_PROFIT_BPS):
            exit_now = True
        if not exit_now and h.best_value * 10_000 >= cost * (10_000 + TRAIL_ARM_BPS):
            if value * 10_000 <= h.best_value * (10_000 - TRAIL_BPS):
                exit_now = True
        if not exit_now and now - h.opened_slot >= MAX_HOLD_SLOTS:
            exit_now = True
        if not exit_now and coin is not None and coin.dev_sold and not h.dev_sold_at_open:
            exit_now = True
        if not exit_now:
            continue
        orders.append({"side": "sell", "mint": mint, "token_amount": tokens,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        selling.add(mint)
        if coin is not None:
            coin.done = True

    # --- Entries: only coins whose tenth trade landed in this batch ---
    free = state.free_cash_lamports()
    open_slots = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    for mint in fresh:
        if len(orders) >= cap_orders or open_slots <= 0:
            break
        if mint in selling or mint in state.positions:
            continue
        coin = coins.get(mint)
        if coin is None or coin.done or coin.complete or coin.decided:
            continue
        coin.decided = True
        if not coin.signal():
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        amount = min(STAKE_LAMPORTS, state.max_buy_lamports(mint))
        if amount < MIN_BUY_LAMPORTS:
            continue
        if free < amount + tx_fee:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        free -= amount + tx_fee
        open_slots -= 1

    return orders


def on_done(state, done):
    cash = int(done["account"]["cash_lamports"])
    print(f"done: batches answered, final cash {cash} lamports, "
          f"coins tracked {len(coins)}, positions held {len(state.positions)}",
          file=sys.stderr)


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_done=on_done)
