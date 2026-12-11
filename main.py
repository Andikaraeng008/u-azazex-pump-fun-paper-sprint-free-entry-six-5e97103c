"""Mature-curve flow-confirmed pyramid: deterministic Pump.fun paper bot.

Paper money only. Skips the raw launch: a coin must age past the first
slots, build real reserve and a broad buyer base, then show accelerating
buy flow (recent buys dominating sells and exceeding the prior window)
before a first tranche is bought. A second tranche pyramids only into a
position already in profit while flow stays healthy. Exits: take-profit,
stop-loss, creator sell, flow reversal, or time limit. No clock, no
randomness, no network.
"""
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = 1_000_000_000
MIN_AGE = 10            # slots: past raw launch
MAX_AGE = 400
MIN_RESERVE = 10 * SOL
MAX_RESERVE = 60 * SOL
MIN_BUYERS = 25
MAX_RUNUP = 2.0
STAKE = 150_000_000    # 0.12 SOL first tranche
ADD = 80_000_000       # 0.08 SOL pyramid tranche
MIN_BUY = 20_000_000
TP = 0.20
SL = 0.08
MAX_HOLD = 40
FEE_BPS = 125

coins = {}
held = {}      # mint -> [opened_slot, tranches]
selling = set()


def sell_value(tokens, vq, vt):
    if tokens <= 0 or vt <= 0:
        return 0
    q = tokens * vq // (vt + tokens)
    return q - (q * FEE_BPS + 9999) // 10000


def flow(c, now):
    """(recent buy, recent sell, prior buy) over 4-slot windows."""
    rb = rs = pb = 0
    for slot, buy, sol in c["hist"]:
        if slot > now - 4:
            if buy:
                rb += sol
            else:
                rs += sol
        elif slot > now - 8 and buy:
            pb += sol
    return rb, rs, pb


def healthy(c, now):
    rb, rs, pb = flow(c, now)
    return rb >= 1_000_000_000 and rb > rs * 3 and rb >= pb


def on_batch(state, batch):
    now = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            coins[mint] = {"create": e["slot"], "creator": e.get("creator"),
                           "vq0": int(e["virtual_quote_reserves"]),
                           "vt0": int(e["virtual_token_reserves"]),
                           "buyers": set(), "dev_sold": False, "done": False,
                           "hist": deque()}
        elif e["event"] == "TradeEvent":
            c = coins.get(mint)
            if c is None:
                continue
            sol = int(e.get("sol_amount") or e.get("quote_amount") or 0)
            is_dev = e.get("user") == c["creator"]
            c["hist"].append((e["slot"], bool(e["is_buy"]), sol))
            while c["hist"] and c["hist"][0][0] <= now - 12:
                c["hist"].popleft()
            if e["is_buy"] and not is_dev:
                c["buyers"].add(e.get("user"))
            elif not e["is_buy"] and is_dev:
                c["dev_sold"] = True
        else:
            c = coins.get(mint)
            if c is not None:
                c["done"] = True
    for f in batch.get("fills", []):
        if str(f.get("client_id", "")).startswith("_"):
            held.pop(f["mint"], None)
            selling.discard(f["mint"])
        elif f.get("side") == "buy" and f.get("status") == "filled":
            h = held.setdefault(f["mint"], [f["slot"], 0])
            h[1] += 1
    pending = {p.order["mint"] for p in state.pending.values()}
    selling.intersection_update(pending | set(state.positions))
    orders = []
    caps = state.hello["caps"]
    cap_orders = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    # exits first
    for mint, pos in list(state.positions.items()):
        if len(orders) >= cap_orders:
            break
        if mint in selling or mint in pending:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.virtual_token_reserves <= 0:
            continue
        value = sell_value(pos.token_amount, curve.virtual_quote_reserves,
                           curve.virtual_token_reserves) - tx
        basis = pos.cost_lamports
        c = coins.get(mint)
        opened = held.get(mint, [now, 1])[0]
        rb, rs, _ = flow(c, now) if c else (0, 0, 0)
        reversal = rs > rb * 2 and rs >= 150_000_000
        exit_now = (
            basis > 0 and (value >= basis * (1 + TP) or value <= basis * (1 - SL))
        ) or now - opened >= MAX_HOLD or (c is not None and c["dev_sold"]) or reversal
        if exit_now and pos.token_amount > 0:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount,
                           "max_slippage_bps": 10000})
            selling.add(mint)
            if c is not None:
                c["done"] = True
    free = state.free_cash_lamports() - tx * len(orders)
    open_count = state.committed_position_count()
    # pyramid adds into profitable positions with healthy flow
    for mint, pos in list(state.positions.items()):
        if len(orders) >= cap_orders:
            break
        h = held.get(mint)
        c = coins.get(mint)
        if not h or h[1] >= 2 or c is None or c["done"] or mint in pending:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or curve.virtual_token_reserves <= 0:
            continue
        value = sell_value(pos.token_amount, curve.virtual_quote_reserves,
                           curve.virtual_token_reserves) - tx
        if pos.cost_lamports <= 0 or value < pos.cost_lamports * 1.08:
            continue
        if c["dev_sold"] or not healthy(c, now):
            continue
        amount = min(ADD, state.max_buy_lamports(mint))
        if amount < MIN_BUY or free < amount + tx * 6:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": 10000})
        free -= amount + tx
        h[1] = 2
    # new entries: mature curve + accelerating flow
    for mint, c in list(coins.items()):
        if len(orders) >= cap_orders:
            break
        if c["done"] or mint in state.positions or mint in pending:
            continue
        age = now - c["create"]
        if age > MAX_AGE:
            c["done"] = True
            continue
        if age < MIN_AGE or open_count >= caps["max_open_positions"]:
            continue
        if c["dev_sold"] or len(c["buyers"]) < MIN_BUYERS:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        rq = curve.real_quote_reserves
        if rq < MIN_RESERVE or rq > MAX_RESERVE:
            continue
        vt, vq = curve.virtual_token_reserves, curve.virtual_quote_reserves
        if vt <= 0 or c["vq0"] <= 0 or c["vt0"] <= 0:
            continue
        if (vq * c["vt0"]) / (vt * c["vq0"]) > MAX_RUNUP:
            continue
        if not healthy(c, now):
            continue
        amount = min(STAKE, state.max_buy_lamports(mint))
        if amount < MIN_BUY or free < amount + tx * 6:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": 10000})
        free -= amount + tx
        open_count += 1
        c["done"] = True
    if len(coins) > 20000:
        for mint in [m for m, c in coins.items()
                     if now - c["create"] > 500 and m not in state.positions]:
            del coins[mint]
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
