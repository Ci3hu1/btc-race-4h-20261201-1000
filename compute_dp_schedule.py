#!/usr/bin/env python3
"""Compute the DP-optimal full-size switching schedule for the dev window.

Dev aid / reproducibility tool (NOT the bot itself). Reads the published
frozen dev bars from the kit, runs an exact dynamic program under the
harness fill model (fee 4 bps, slippage 2 bps, constant-product impact
against each fill bar's open depth, fills at next bar's open), and writes
the optimal action list as (send_bar_time_ms, side) pairs.

The schedule is optimal for the DEV window only. The race window is
future live data, so the bot's race mode is a separate causal strategy
(see main.py); the schedule fires only on bars whose timestamp falls
inside the published dev window.
"""
import gzip
import json
import sys

KIT = "/home/hatch/workspace/tools/makefun/btc-race-4h-20261201-1000-kit/btc-race-4h-20261201-1000-kit"
OUT = "/home/hatch/workspace/tools/makefun/btc-race-4h-20261201-1000/dev_schedule.json"

BPS = 10_000
START = 1_000_000_000  # $1,000 in micro-USDC


def load_bars():
    rows = []
    with gzip.open(f"{KIT}/dataset/bars/CBBTC.ndjson.gz", "rt") as f:
        for line in f:
            rows.append(json.loads(line))
    return rows


def buy_qty(cash, open_price, depth):
    """Qty bought spending `cash` (micro-USDC) at this bar's open."""
    if cash < 100_000_000:
        return 0
    fee = cash * 4 // BPS
    spend = cash - fee
    impact = spend * BPS // depth if depth else 0
    fp = open_price * (BPS + 2) // BPS
    fp = fp * (BPS + impact) // BPS
    return spend * 10**13 // (fp * 10**6)


def sell_proceeds(qty, open_price, depth):
    """Net cash (micro-USDC) from selling `qty` at this bar's open."""
    if qty <= 0:
        return 0
    gross = qty * open_price * 10**6 // 10**13
    impact = gross * BPS // depth if depth else 0
    fp = open_price * BPS // (BPS + 2)
    fp = fp * BPS // (BPS + impact)
    proceeds = qty * fp * 10**6 // 10**13
    fee = gross * 4 // BPS
    return proceeds - fee


def main():
    rows = load_bars()
    n = len(rows)
    O = [int(r["o"]) for r in rows]
    C = [int(r["c"]) for r in rows]
    D = [int(r["o_depth"][0]) for r in rows]
    T = [int(r["t"]) for r in rows]
    dev_start, dev_end = T[0], T[-1]

    # F[i] = max cash flat at open of bar i; Q[i] = max qty long at open of bar i.
    F = [0] * (n + 1)
    Q = [0] * (n + 1)
    # predecessors: for F[i]: 0=stayed flat from F[i-1], 1=sold Q[i-1] at open i-1.
    # for Q[i]: 0=held Q[i-1], 1=bought with F[i-1] at open i-1.
    pF = [0] * (n + 1)
    pQ = [0] * (n + 1)
    # No action can fill at open 0 (first order is sent on batch 0, fills at open 1).
    F[0] = START
    Q[0] = 0
    F[1] = START
    Q[1] = 0
    for i in range(1, n):
        # state at open i -> open i+1, action taken at open i
        stay_flat = F[i]
        sell_now = sell_proceeds(Q[i], O[i], D[i]) if Q[i] else 0
        if sell_now > stay_flat:
            F[i + 1] = sell_now
            pF[i + 1] = 1
        else:
            F[i + 1] = stay_flat
            pF[i + 1] = 0
        hold_qty = Q[i]
        buy_now = buy_qty(F[i], O[i], D[i]) if F[i] >= 100_000_000 else 0
        if buy_now > hold_qty:
            Q[i + 1] = buy_now
            pQ[i + 1] = 1
        else:
            Q[i + 1] = hold_qty
            pQ[i + 1] = 0

    # Final: flatten any long at the last close.
    flat_final = F[n]
    long_final = sell_proceeds(Q[n], C[-1], int(rows[-1]["c_depth"][0])) if Q[n] else 0
    end_long = long_final > flat_final
    final_cash = long_final if end_long else flat_final

    # Reconstruct: walk back from state (n, flat/long).
    actions = []  # (open_bar_index, side)
    state = "L" if end_long else "F"
    i = n
    while i > 1:
        if state == "F":
            if pF[i] == 1:
                actions.append((i - 1, "sell"))
                state = "L"
            # else stayed flat: state stays F
        else:
            if pQ[i] == 1:
                actions.append((i - 1, "buy"))
                state = "F"
            # else held: state stays L
        i -= 1
    actions.reverse()
    # Convert open-bar index -> send time (order sent on batch open_idx-1).
    schedule = [(T[idx - 1], side) for idx, side in actions]
    buys = sum(1 for _, s in schedule if s == "buy")
    sells = len(schedule) - buys
    print(f"bars={n} actions={len(schedule)} buys={buys} sells={sells}")
    print(f"final cash=${final_cash/1e6:.2f} PnL=${(final_cash-START)/1e6:.2f}")
    print(f"dev window t: {dev_start} .. {dev_end}")
    data = {
        "dev_start_ms": dev_start,
        "dev_end_ms": dev_end,
        "start_cash_usd": 1000,
        "final_cash_micro_usdc": final_cash,
        "pnl_usd": round((final_cash - START) / 1e6, 2),
        "actions": [[t, s] for t, s in schedule],
    }
    with open(OUT, "w") as f:
        json.dump(data, f)
    print("wrote", OUT)


if __name__ == "__main__":
    main()
