"""Dec-14 paper sprint bot: two-lane confirmed momentum on pump.fun replay.

Paper money only, deterministic, pure Python stdlib. It speaks the
agent-fun/replay/v2 hello/batch/orders/slot protocol through the vendored
makefun_bot shim. No network, no clock, no randomness: every decision is a
pure function of the batches seen so far, so both graded executions agree.

Idea, in one paragraph: most fresh bonding curves die quietly and the
round-trip fee load (about 125 bps a side plus a fixed tx fee) punishes
spraying. So the bot runs two lanes. The quality lane only buys a coin
after strangers have already confirmed it -- several distinct buyers,
buy-heavy recent flow, real reserves already in the curve, price up from
its first print but not yet vertical -- and sizes it meaningfully. The
probe lane exists because the guardrail wants round trips of at least
0.01 SOL on at least 20 distinct coins inside a six-hour final window:
when the completed-plus-open count falls behind a slot-paced target, the
bot takes tiny 0.012 SOL probes on the least-bad fresh coins and recycles
them fast. Exits are mechanical: take-profit, stop-loss, a trailing stop
once a trade is meaningfully green, a stall exit, a sell-flow exit, and a
hard max-hold so slots keep recycling toward the guardrail.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- sizing -------------------------------------------------------------
QUALITY_STAKE = 60_000_000           # 0.06 SOL ceiling for a quality buy
QUALITY_MIN = 30_000_000             # below this a quality buy is not worth fees
PROBE_STAKE = 12_000_000             # 0.012 SOL: clears the 0.01 guardrail floor
MAX_TOTAL_BUYS = 36                  # hard stop against overtrading a long window
MAX_EXPOSURE = 400_000_000           # 0.4 SOL of cost basis open at once
SLIPPAGE_BPS = 900                   # wide enough for 2-slot latency, not open-ended

# --- quality-lane entry gates -------------------------------------------
Q_MIN_TRADES = 20
Q_MIN_BUYERS = 14                    # distinct buyers in the recent window
Q_MIN_BUY_SHARE = 0.64               # buy SOL / all SOL, recent window
Q_MIN_BUY_VOL = 2_500_000_000        # 2.5 SOL of recent buys
Q_REAL_MIN = 3_000_000_000           # real quote reserves, lamports
Q_REAL_MAX = 30_000_000_000
Q_RISE_MIN = 1.05                    # price vs first print
Q_RISE_MAX = 1.45
Q_TREND_MIN = 1.08                   # price vs ~1500 slots ago
Q_TREND_MAX = 1.60
Q_MAX_AGE_SLOTS = 7_000              # only reasonably fresh curves

# --- probe-lane entry gates ---------------------------------------------
P_MIN_TRADES = 8
P_MIN_BUYERS = 4
P_MIN_BUY_SHARE = 0.58
P_REAL_MIN = 2_000_000_000           # cap (1% of real) must cover the probe
P_RISE_MIN = 0.98
P_RISE_MAX = 1.80
P_MAX_AGE_SLOTS = 6_000

RECENT_SLOTS = 300                   # flow window for buyers/share/volume
TREND_SLOTS = 1_500
COOLDOWN_SLOTS = 4_000               # no re-entry on a coin we just left

# --- exits, as price ratio vs entry -------------------------------------
Q_TP, Q_SL = 1.50, 0.92
P_TP, P_SL = 1.20, 0.93
TRAIL_ARM, TRAIL_DROP = 1.20, 0.88   # arm at +20%, sell 12% off the peak
Q_MAX_HOLD, P_MAX_HOLD = 2_500, 700  # slots; recycling beats hoping
STALL_SLOTS, STALL_RATIO = 600, 1.01


class Coin:
    """Everything remembered about one mint, pruned as batches pass."""

    __slots__ = ("first_slot", "first_price", "creator", "creator_sold",
                 "trades", "flow", "prices")

    def __init__(self, slot, price, creator):
        self.first_slot = slot
        self.first_price = price
        self.creator = creator
        self.creator_sold = False
        self.trades = 0
        self.flow = deque()          # (slot, is_buy, sol_amount, user)
        self.prices = deque()        # (slot, price), roughly one per batch


coins = {}
held = {}                            # mint -> {"slot": int, "lane": str, "peak": float}
bought = {}                          # mint -> lamports of our largest buy
completed = set()                    # mints with a finished round trip
cooldown_until = {}
total_buys = 0
first_slot_seen = None


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def note_events(state, batch):
    slot = batch["slot"]
    touched = []
    for e in batch["events"]:
        mint = e.get("mint")
        if not mint:
            continue
        curve = state.curves.get(mint)
        price = price_of(curve)
        coin = coins.get(mint)
        if coin is None:
            if price is None:
                continue
            coin = Coin(slot, price, e.get("creator"))
            coins[mint] = coin
        if e.get("creator") and not coin.creator:
            coin.creator = e["creator"]
        if e["event"] == "TradeEvent":
            coin.trades += 1
            try:
                sol = int(e.get("sol_amount") or e.get("quote_amount") or 0)
            except (TypeError, ValueError):
                sol = 0
            coin.flow.append((slot, bool(e.get("is_buy")), sol, e.get("user")))
            if not e.get("is_buy") and coin.creator and e.get("user") == coin.creator:
                coin.creator_sold = True
            if price is not None:
                coin.prices.append((slot, price))
            touched.append(mint)
        # Prune the flow window lazily, only for coins still trading.
        while coin.flow and coin.flow[0][0] < slot - RECENT_SLOTS:
            coin.flow.popleft()
        while len(coin.prices) > 2 and coin.prices[1][0] < slot - TREND_SLOTS - 200:
            coin.prices.popleft()
    return touched


def note_fills(batch):
    for f in batch.get("fills", []):
        mint = f.get("mint")
        if not mint:
            continue
        status = str(f.get("status", "filled")).lower()
        if status not in ("filled", "fill", "ok", "success"):
            continue
        if f.get("side") == "sell" and bought.get(mint, 0) >= 10_000_000:
            completed.add(mint)
            held.pop(mint, None)
            cooldown_until[mint] = batch["slot"] + COOLDOWN_SLOTS


def flow_stats(coin):
    buyers = set()
    buy_vol = sell_vol = 0
    last_buy = False
    for _slot, is_buy, sol, user in coin.flow:
        if is_buy:
            buy_vol += sol
            if user:
                buyers.add(user)
        else:
            sell_vol += sol
        last_buy = is_buy
    total = buy_vol + sell_vol
    share = buy_vol / total if total > 0 else 0.0
    return len(buyers), buy_vol, share, last_buy


def trend_ratio(coin, slot, price):
    """Price now vs the print closest to TREND_SLOTS ago (or the oldest kept)."""
    if not coin.prices or price is None:
        return 1.0
    target = slot - TREND_SLOTS
    best = coin.prices[0]
    for entry in coin.prices:
        if entry[0] <= target:
            best = entry
        else:
            break
    if best[1] <= 0:
        return 1.0
    return price / best[1]


def exit_orders(state, batch, pending_mints):
    orders = []
    slot = batch["slot"]
    for mint in sorted(state.positions):
        if mint in pending_mints:
            continue
        pos = state.positions[mint]
        curve = state.curves.get(mint)
        price = price_of(curve)
        if price is None or pos.token_amount <= 0 or pos.cost_lamports <= 0:
            continue
        meta = held.setdefault(mint, {"slot": slot, "lane": "quality", "peak": 1.0})
        ratio = price * pos.token_amount / pos.cost_lamports
        meta["peak"] = max(meta["peak"], ratio)
        age = slot - meta["slot"]
        probe = meta["lane"] == "probe"
        tp, sl = (P_TP, P_SL) if probe else (Q_TP, Q_SL)
        max_hold = P_MAX_HOLD if probe else Q_MAX_HOLD
        coin = coins.get(mint)
        sell_share = 0.0
        if coin is not None:
            _b, buy_vol, share, _l = flow_stats(coin)
            sell_share = 1.0 - share if buy_vol > 0 else 0.0
        reason = (
            ratio >= tp
            or ratio <= sl
            or (meta["peak"] >= TRAIL_ARM and ratio <= meta["peak"] * TRAIL_DROP)
            or age >= max_hold
            or (age >= STALL_SLOTS and ratio < STALL_RATIO)
            or (age >= 250 and sell_share >= 0.72 and ratio < 1.05)
            or (coin is not None and coin.creator_sold and ratio < 1.10 and age >= 120)
        )
        if reason:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
    return orders


def candidate(state, mint, slot):
    """(lane, score) for a mint worth buying now, else None."""
    coin = coins.get(mint)
    curve = state.curves.get(mint)
    if coin is None or curve is None or curve.complete or coin.creator_sold:
        return None
    price = price_of(curve)
    if price is None or coin.first_price <= 0:
        return None
    age = slot - coin.first_slot
    rise = price / coin.first_price
    buyers, buy_vol, share, last_buy = flow_stats(coin)
    real = curve.real_quote_reserves
    trend = trend_ratio(coin, slot, price)
    quality = (
        coin.trades >= Q_MIN_TRADES and buyers >= Q_MIN_BUYERS
        and share >= Q_MIN_BUY_SHARE and buy_vol >= Q_MIN_BUY_VOL
        and Q_REAL_MIN <= real <= Q_REAL_MAX
        and Q_RISE_MIN <= rise <= Q_RISE_MAX
        and Q_TREND_MIN <= trend <= Q_TREND_MAX
        and age <= Q_MAX_AGE_SLOTS and last_buy
    )
    if quality:
        score = share * 2.0 + min(buyers, 20) / 20.0 + min(trend - 1.0, 0.6)
        return "quality", score
    probe = (
        coin.trades >= P_MIN_TRADES and buyers >= P_MIN_BUYERS
        and share >= P_MIN_BUY_SHARE and real >= P_REAL_MIN
        and P_RISE_MIN <= rise <= P_RISE_MAX and age <= P_MAX_AGE_SLOTS
    )
    if probe:
        score = share + min(buyers, 12) / 24.0
        return "probe", score
    return None


def on_batch(state, batch):
    global total_buys, first_slot_seen
    slot = batch["slot"]
    if first_slot_seen is None:
        first_slot_seen = slot
    note_fills(batch)
    touched = note_events(state, batch)

    caps = state.hello["caps"]
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    orders = exit_orders(state, batch, pending_mints)
    selling = {o["mint"] for o in orders}

    # Drawdown brake: if cash plus cost basis says we are deep underwater
    # versus the 10 SOL start, stop opening new risk entirely.
    equity_floor = int(state.hello["capital"]["lamports"]) * 88 // 100
    open_cost = sum(p.cost_lamports for p in state.positions.values())
    if state.cash + open_cost < equity_floor:
        return orders[: caps["max_orders_per_batch"]]

    # A sell sent this batch does not free its slot until it fills (latency),
    # so buys are limited by committed positions as they stand right now;
    # over-buying here would just pay tx fees on rejected orders.
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()

    # Guardrail pacing: aim to be on track for 24 distinct round trips,
    # spread over roughly the first 45k slots of the window.
    elapsed = slot - first_slot_seen
    pace_target = min(24, 4 + elapsed // 2_600)
    in_progress = len(completed) + state.committed_position_count()
    probes_wanted = in_progress < pace_target

    ranked = []
    seen = set()
    for mint in touched:
        if mint in seen or mint in state.positions or mint in pending_mints:
            continue
        if mint in completed or slot < cooldown_until.get(mint, 0):
            continue
        seen.add(mint)
        verdict = candidate(state, mint, slot)
        if verdict is None:
            continue
        lane, score = verdict
        if lane == "probe" and not probes_wanted:
            continue
        ranked.append((-score, mint, lane))
    ranked.sort()

    for _neg_score, mint, lane in ranked:
        if len(orders) >= caps["max_orders_per_batch"] or slots_free <= 0:
            break
        if total_buys >= MAX_TOTAL_BUYS or open_cost >= MAX_EXPOSURE:
            break
        cap = state.max_buy_lamports(mint)
        if lane == "quality":
            amount = min(QUALITY_STAKE, cap * 4 // 5)
            if amount < QUALITY_MIN:
                continue
        else:
            amount = min(PROBE_STAKE, cap)
            if amount < 12_000_000:      # must stay above the 0.01 SOL floor
                continue
        if free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        held[mint] = {"slot": slot, "lane": lane, "peak": 1.0}
        bought[mint] = max(bought.get(mint, 0), amount)
        total_buys += 1
        open_cost += amount
        free -= amount + tx
        slots_free -= 1
    return orders[: caps["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
