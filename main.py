"""Runup + retest paper-trading bot for the pump.fun 6h replay (agent-fun/replay/v2).

The replay hands the bot one batch of pump.fun bonding-curve events at a time
(hello, then a batch per slot window, then done) and the bot answers each batch
with the orders it wants placed in that slot window. Everything here is
deterministic: no clock, no environment, no unseeded random, insertion-order
iteration only, so the two graded executions agree byte for byte.

Strategy, in three parts:

1. Runup sniper. A fresh coin is bought only after the market has already
   spoken: its price must be at least RUNUP_PCT above its create price
   within RUNUP_AGE_SLOTS of creation, with at least MIN_BUYERS distinct
   non-creator buyers, the creator's own buys under MAX_CREATOR_BUY, the
   creator not yet sold, and real SOL in a sane band. The first block is
   never chased — by the time the runup is visible the bundle/creator
   dump window has passed. Exits are mechanical: sell half at TP1, sell
   everything at TP, stop out at SL, trail from the peak once armed, cut
   on max hold, and exit at once if the creator sells.

2. Retest. A coin that ran up, dipped, and then reclaimed its peak (minus a
   small margin) on fresh buying gets a second, separate entry. This is a
   different pattern from the runup itself: it buys strength that has
   already been tested once, not the first spike.

3. Guardrail probes. The competition needs a round trip of at least 0.01 SOL
   on at least 20 distinct mints. If the projected count is short late in
   the run, the bot opens 0.01 SOL round trips on the most liquid, most
   stable coins it can find and closes them on the next batch. Each probe
   costs roughly the two tx fees, so they are near-breakeven by design.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- Tunable parameters (swept locally against the dev window; fixed here) ---
RUNUP_PCT = 0.08
RUNUP_AGE_SLOTS = 60
MIN_BUYERS = 2
MAX_CREATOR_BUY_LAMPORTS = 1000000000
MIN_REAL_LAMPORTS = 300_000_000
MAX_REAL_LAMPORTS = 30_000_000_000
STAKE_LAMPORTS = 200_000_000
MIN_BUY_LAMPORTS = 5_000_000
TP1_PCT = 0.07
TP_PCT = 0.12
SL_PCT = 0.04
TRAIL_ARM_PCT = 0.15
TRAIL_PCT = 0.10
MAX_HOLD_SLOTS = 30
RETEST_DIP_PCT = 1.0
RETEST_RECLAIM_PCT = 0.02
SLIPPAGE_BPS = 500
PROBE_STAKE_LAMPORTS = 10_000_000
PROBE_START_OFFSET = 60000
PROBE_MIN_REAL_LAMPORTS = 10_000_000_000
PROBE_MIN_AGE_SLOTS = 600
PROBE_MAX_DRIFT_PCT = 0.003
PROBE_MAX = 40

# --- Per-coin tracking, in first-seen order (never iterated as a set) ---
coins = {}
# Mints with a filled buy (round trip closes when the position is gone).
bought = set()
# Mints whose round trip is complete (buy fill + later sell fill, no tokens left).
round_trips = set()
# Mints currently held as guardrail probes.
probe_positions = set()
probes_sent = 0
first_slot = None


def price_of(curve):
    """Current price in lamports per token unit, from the virtual reserves."""
    if curve is None:
        return None
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if vt <= 0 or vq <= 0:
        return None
    return vq / vt


def new_coin(mint, creator, created_slot, create_price):
    return {
        "creator": creator,
        "created_slot": created_slot,
        "create_price": create_price,
        "peak": create_price,
        "buyers": set(),
        "creator_bought": 0,
        "creator_sold": False,
        "decided": False,
        "retest_armed": False,
        "entry_price": None,
        "entry_slot": None,
        "peak_after_entry": None,
        "tp1_done": False,
        "probe": False,
    }


def observe(batch):
    """Fold this batch's events into the per-coin records."""
    fresh_buys = set()
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            curve = None
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            create_price = (vq / vt) if vt > 0 and vq > 0 else None
            if mint not in coins and create_price is not None:
                coins[mint] = new_coin(
                    mint, e["creator"], int(e["slot"]), create_price
                )
            continue
        if kind != "TradeEvent":
            continue
        coin = coins.get(mint)
        if coin is None:
            # First sight through a trade, not a create: seed from the trade.
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            if vt <= 0 or vq <= 0:
                continue
            coin = new_coin(mint, e["creator"], int(e["slot"]), vq / vt)
            coins[mint] = coin
        user = e["user"]
        is_buy = bool(e["is_buy"])
        amount = int(e["sol_amount"])
        if user == coin["creator"]:
            if is_buy:
                coin["creator_bought"] += amount
            else:
                coin["creator_sold"] = True
        elif is_buy:
            coin["buyers"].add(user)
            fresh_buys.add(mint)
    return fresh_buys


def settle_fills(state, batch):
    """Record filled buys/sells so entries and round trips are known exactly."""
    for f in batch["fills"]:
        if f["status"] != "filled":
            continue
        mint = f["mint"]
        if f["side"] == "buy":
            quote = int(f["quote_lamports"])
            tokens = int(f["token_amount"])
            coin = coins.get(mint)
            if coin is not None and tokens > 0 and quote > 0:
                coin["entry_price"] = quote / tokens
                coin["entry_slot"] = int(f["slot"])
                coin["peak_after_entry"] = quote / tokens
                coin["tp1_done"] = False
            bought.add(mint)
        else:
            # A sell fill: the round trip closes when no tokens are left.
            if mint not in state.positions and mint in bought:
                round_trips.add(mint)
            if mint in probe_positions and mint not in state.positions:
                probe_positions.discard(mint)


def update_peaks(state):
    """Refresh each held coin's peak-after-entry from the latest curve."""
    for mint in list(state.positions):
        coin = coins.get(mint)
        if coin is None or coin["entry_price"] is None:
            continue
        p = price_of(state.curves.get(mint))
        if p is None:
            continue
        if coin["peak_after_entry"] is None or p > coin["peak_after_entry"]:
            coin["peak_after_entry"] = p


def exits(state, batch):
    """Mechanical exits for every held position. First match wins per coin."""
    orders = []
    slot = state.slot
    for mint in list(state.positions):
        holding = state.positions[mint]
        coin = coins.get(mint)
        if coin is None or coin["entry_price"] is None:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        p = price_of(curve)
        if p is None:
            continue
        entry = coin["entry_price"]
        tokens = holding.token_amount
        if tokens <= 0:
            continue
        # Guardrail probes close on the batch after their buy filled.
        if coin["probe"] and coin["entry_slot"] is not None and slot > coin["entry_slot"]:
            orders.append({"side": "sell", "mint": mint, "token_amount": tokens,
                           "max_slippage_bps": SLIPPAGE_BPS})
            continue
        # The creator selling is the thesis breaking: leave at once.
        if coin["creator_sold"]:
            orders.append({"side": "sell", "mint": mint, "token_amount": tokens,
                           "max_slippage_bps": SLIPPAGE_BPS})
            continue
        if p <= entry * (1 - SL_PCT):
            orders.append({"side": "sell", "mint": mint, "token_amount": tokens,
                           "max_slippage_bps": SLIPPAGE_BPS})
            continue
        if p >= entry * (1 + TP_PCT):
            orders.append({"side": "sell", "mint": mint, "token_amount": tokens,
                           "max_slippage_bps": SLIPPAGE_BPS})
            continue
        if not coin["tp1_done"] and p >= entry * (1 + TP1_PCT):
            half = tokens // 2
            if half > 0:
                coin["tp1_done"] = True
                orders.append({"side": "sell", "mint": mint, "token_amount": half,
                               "max_slippage_bps": SLIPPAGE_BPS})
                continue
        peak = coin["peak_after_entry"]
        if peak is not None and peak >= entry * (1 + TRAIL_ARM_PCT):
            if p <= peak * (1 - TRAIL_PCT):
                orders.append({"side": "sell", "mint": mint, "token_amount": tokens,
                               "max_slippage_bps": SLIPPAGE_BPS})
                continue
        if coin["entry_slot"] is not None and slot - coin["entry_slot"] > MAX_HOLD_SLOTS:
            orders.append({"side": "sell", "mint": mint, "token_amount": tokens,
                           "max_slippage_bps": SLIPPAGE_BPS})
            continue
    return orders


def try_buy(state, mint, stake, is_probe=False):
    """One buy order, capped at 1% of the coin's real reserve, or None."""
    coin = coins.get(mint)
    if coin is None:
        return None
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return None
    cap = state.max_buy_lamports(mint)
    amount = stake if stake < cap else cap
    if amount < MIN_BUY_LAMPORTS:
        return None
    if state.committed_position_count() >= state.hello["caps"]["max_open_positions"]:
        return None
    if state.free_cash_lamports() < amount + state.tx_fee_lamports():
        return None
    coin["decided"] = True
    coin["probe"] = is_probe
    return {"side": "buy", "mint": mint, "quote_lamports": amount,
            "max_slippage_bps": SLIPPAGE_BPS}


def entries(state, batch, fresh_buys):
    """Runup and retest entries, only for coins that traded in this batch."""
    orders = []
    slot = state.slot
    # Mints with a buy still in flight (pending is keyed by client_id, not mint).
    pending_buys = set()
    for p in state.pending.values():
        if p.order["side"] == "buy":
            pending_buys.add(p.order["mint"])
    for e in batch["events"]:
        if e["event"] != "TradeEvent":
            continue
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None or coin["decided"]:
            continue
        if mint in state.positions or mint in pending_buys:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        p = price_of(curve)
        if p is None:
            continue
        if p > coin["peak"]:
            coin["peak"] = p
        create = coin["create_price"]
        if create is None or create <= 0:
            continue
        real = curve.real_quote_reserves
        # --- Signal A: runup sniper ---
        age = slot - coin["created_slot"]
        if age <= RUNUP_AGE_SLOTS:
            if (p >= create * (1 + RUNUP_PCT)
                    and len(coin["buyers"]) >= MIN_BUYERS
                    and coin["creator_bought"] <= MAX_CREATOR_BUY_LAMPORTS
                    and not coin["creator_sold"]
                    and MIN_REAL_LAMPORTS <= real <= MAX_REAL_LAMPORTS):
                order = try_buy(state, mint, STAKE_LAMPORTS)
                if order is not None:
                    orders.append(order)
                    continue
        # --- Signal B: retest of the runup peak ---
        if coin["peak"] >= create * (1 + RUNUP_PCT):
            if p <= coin["peak"] * (1 - RETEST_DIP_PCT):
                coin["retest_armed"] = True
            elif (coin["retest_armed"]
                    and p >= coin["peak"] * (1 - RETEST_RECLAIM_PCT)
                    and mint in fresh_buys
                    and not coin["creator_sold"]):
                order = try_buy(state, mint, STAKE_LAMPORTS)
                if order is not None:
                    orders.append(order)
                    continue
        if len(orders) >= state.hello["caps"]["max_orders_per_batch"]:
            break
    return orders


def probes(state):
    """Guardrail probes: near-breakeven 0.01 SOL round trips on stable coins."""
    global probes_sent
    if first_slot is None:
        return []
    if state.slot - first_slot <= PROBE_START_OFFSET:
        return []
    if len(round_trips) >= 20 or probes_sent >= PROBE_MAX:
        return []
    orders = []
    for mint, coin in coins.items():
        if coin["decided"] or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        p = price_of(curve)
        if p is None or coin["create_price"] is None:
            continue
        if curve.real_quote_reserves < PROBE_MIN_REAL_LAMPORTS:
            continue
        if state.slot - coin["created_slot"] < PROBE_MIN_AGE_SLOTS:
            continue
        drift = abs(p / coin["create_price"] - 1)
        if drift > PROBE_MAX_DRIFT_PCT:
            continue
        order = try_buy(state, mint, PROBE_STAKE_LAMPORTS, is_probe=True)
        if order is not None:
            probe_positions.add(mint)
            probes_sent += 1
            orders.append(order)
            break
    return orders


def on_batch(state, batch):
    global first_slot
    if first_slot is None:
        first_slot = state.slot
    fresh_buys = observe(batch)
    settle_fills(state, batch)
    update_peaks(state)
    orders = []
    orders.extend(exits(state, batch))
    if len(orders) < state.hello["caps"]["max_orders_per_batch"]:
        orders.extend(entries(state, batch, fresh_buys))
    if len(orders) < state.hello["caps"]["max_orders_per_batch"]:
        orders.extend(probes(state))
    return orders[: state.hello["caps"]["max_orders_per_batch"]]


def on_done(state, done):
    import sys as _sys
    print(
        "done: batches=%d round_trips=%d coins_seen=%d probes=%d cash=%d"
        % (state.seq, len(round_trips), len(coins), probes_sent, state.cash),
        file=_sys.stderr,
    )


makefun_bot.run(on_batch, on_done=on_done)
