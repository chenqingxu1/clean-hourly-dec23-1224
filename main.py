"""Clean hourly Solana paper bot: cross-horizon momentum, sized by volatility.

The scored window is forward hourly bars, so nothing here pretends to know
where price goes next. The bet is narrower: when the 4h, 9h, 18h and 36h
returns of a name agree with each other, that agreement has tended to
persist for a few more hours, and when they disagree the name is noise.
Each symbol is scored on that agreement, damped by its own realised
volatility, and the best three positive scores are held. Position size is
not flat: calmer names and stronger scores earn more weight, jumpy names
earn less, and no name may pass the contest weight cap. When the median
name in the universe is falling, total exposure is halved rather than
filled into a broad selloff; when nothing scores positive the bot sits in
cash, which is the whole mechanism for beating buy-and-hold on a red day.
Held names carry a trailing exit anchored to their highest close since
entry, widened for volatile names so ordinary hourly wiggle does not
shake the bot out. Rebalancing runs every four bars; trailing and
score-break exits are checked every bar. Fully deterministic: no clock,
no network, no environment reads in the trading path, no randomness.
"""
import json
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

HORIZONS = ((4, 0.30), (9, 0.30), (18, 0.25), (36, 0.15))
TOP_N = 3
REBALANCE_EVERY = 4
ENTRY_SCORE = 0.0045
EXIT_SCORE = -0.0020
FULL_EXPOSURE = 0.93
PER_NAME_CEILING = 0.34
MIN_NOTIONAL = 1_000_000
DUST = 0.015
COOLDOWN_BARS = 6

history = {}
peak_close = {}
held_since = {}
cooldown_until = {}


def lookback_return(series, bars):
    if len(series) <= bars:
        return None
    start = series[-bars - 1]
    return series[-1] / start - 1.0 if start > 0 else None


def ema_gap(series, fast_span=5, slow_span=21):
    if len(series) < slow_span:
        return 0.0
    fast = slow = series[0]
    fast_step = 2.0 / (fast_span + 1.0)
    slow_step = 2.0 / (slow_span + 1.0)
    for price in series[1:]:
        fast += fast_step * (price - fast)
        slow += slow_step * (price - slow)
    return fast / slow - 1.0 if slow > 0 else 0.0


def hourly_vol(series, window=30):
    tail = series[-(window + 1):]
    if len(tail) < 6:
        return 0.01
    moves = [math.log(tail[i] / tail[i - 1]) for i in range(1, len(tail)) if tail[i - 1] > 0]
    if len(moves) < 5:
        return 0.01
    mean = sum(moves) / len(moves)
    variance = sum((m - mean) ** 2 for m in moves) / len(moves)
    return max(math.sqrt(variance), 0.0005)


def momentum_score(series):
    """Agreement-weighted cross-horizon return, damped by volatility."""
    parts = []
    for bars, weight in HORIZONS:
        ret = lookback_return(series, bars)
        if ret is not None:
            parts.append((ret, weight))
    if len(parts) < 2:
        return None
    total_weight = sum(w for _, w in parts)
    blended = sum(ret * w for ret, w in parts) / total_weight
    agreeing = sum(1 for ret, _ in parts if (ret > 0) == (blended > 0))
    agreement = agreeing / len(parts)
    # Full agreement across horizons earns a premium; a split tape is
    # discounted hard, because one horizon shouting against the rest is
    # usually a spike, not a trend.
    blended *= 0.55 + 0.60 * agreement
    blended += 0.35 * ema_gap(series)
    return blended / (1.0 + 6.0 * hourly_vol(series))


def plan_targets(scores, vols, weight_cap):
    """Top-3 targets with volatility-scaled weights and regime halving."""
    ranked = sorted(scores, key=lambda s: (-scores[s], s))
    picks = [s for s in ranked if scores[s] > ENTRY_SCORE][:TOP_N]
    if not picks:
        return {}, 0.0
    ordered = sorted(scores.values())
    median = ordered[len(ordered) // 2] if len(ordered) % 2 else 0.5 * (
        ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2])
    breadth = sum(1 for v in scores.values() if v > 0) / len(scores)
    exposure = FULL_EXPOSURE
    if median <= 0 or breadth < 0.5:
        exposure *= 0.5
    # Three picks share the budget under a per-name ceiling; with fewer
    # qualifying names the ceiling rises so exposure is not stranded,
    # but the contest weight cap always wins.
    ceiling = min(weight_cap,
                  max(PER_NAME_CEILING, exposure / len(picks) * 1.05))
    raw = {}
    for symbol in picks:
        strength = math.sqrt(scores[symbol])
        calm = 0.011 / (vols[symbol] + 0.004)
        raw[symbol] = strength * min(max(calm, 0.45), 1.60)
    raw_total = sum(raw.values())
    targets = {s: exposure * raw[s] / raw_total for s in picks}
    # Cap any name that ran away with the budget, hand the freed weight
    # to the names still under the ceiling, repeat until stable.
    for _ in range(TOP_N):
        over = [s for s in targets if targets[s] > ceiling]
        if not over:
            break
        freed = sum(targets[s] - ceiling for s in over)
        for symbol in over:
            targets[symbol] = ceiling
        under = [s for s in targets if s not in over]
        if not under:
            break
        share = freed / len(under)
        for symbol in under:
            targets[symbol] += share
    return targets, exposure


def trailing_broken(symbol, vol):
    series = history.get(symbol) or []
    peak = peak_close.get(symbol)
    if not series or not peak:
        return False
    give_back = max(0.028, 3.2 * vol)
    return series[-1] < peak * (1.0 - give_back)


def slippage_bps(vol):
    return int(min(600, max(220, 220 + 9000 * vol)))


def on_batch(state, batch):
    for bar in batch["bars"]:
        history.setdefault(bar["symbol"], []).append(float(bar["c"]))
    if state.warming_up:
        return []
    bar_index = state.seq - state.warmup_bars
    held = {s: h for s, h in state.positions.items() if h.qty > 0}
    for symbol in sorted(held):
        latest = history[symbol][-1] if history.get(symbol) else 0.0
        if symbol not in held_since:
            held_since[symbol] = bar_index
            peak_close[symbol] = latest
        elif latest > peak_close.get(symbol, 0.0):
            peak_close[symbol] = latest
    for symbol in list(held_since):
        if symbol not in held:
            held_since.pop(symbol, None)
            peak_close.pop(symbol, None)

    scores = {}
    vols = {}
    for symbol in sorted(history):
        value = momentum_score(history[symbol])
        if value is not None:
            scores[symbol] = value
            vols[symbol] = hourly_vol(history[symbol])
    cap_bps = state.hello.get("caps", {}).get("max_weight_bps", 3400)
    weight_cap = max(0.05, cap_bps / 10000.0 * 0.97)
    targets, _exposure = plan_targets(scores, vols, weight_cap)
    for symbol in list(targets):
        if cooldown_until.get(symbol, -1) > bar_index and symbol not in held:
            del targets[symbol]

    exits = set()
    for symbol in sorted(held):
        age = bar_index - held_since.get(symbol, bar_index)
        score_dead = scores.get(symbol, 0.0) <= EXIT_SCORE
        trail_dead = age >= 2 and trailing_broken(symbol, vols.get(symbol, 0.01))
        if score_dead or trail_dead:
            exits.add(symbol)
            cooldown_until[symbol] = bar_index + COOLDOWN_BARS
    rebalance = bar_index % REBALANCE_EVERY == 0
    if not rebalance and not exits:
        return []
    if not rebalance:
        targets = {s: w for s, w in targets.items() if s in held and s not in exits}
    equity = state.equity
    if equity <= 0:
        return []

    orders = []
    for symbol in sorted(held):
        position = held[symbol]
        worth = state.value(symbol, position.qty)
        bps = slippage_bps(vols.get(symbol, 0.01))
        if symbol in exits or symbol not in targets:
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": position.qty, "max_slippage_bps": bps})
        else:
            want = int(targets[symbol] * equity)
            if worth - want > DUST * equity and worth > 0:
                trim = position.qty * (worth - want) // worth
                if trim > 0:
                    orders.append({"side": "sell", "symbol": symbol,
                                   "qty": trim, "max_slippage_bps": bps})
    cash = state.cash
    for symbol in sorted(targets):
        if symbol in exits:
            continue
        position = held.get(symbol)
        worth = state.value(symbol, position.qty) if position else 0
        gap = int(targets[symbol] * equity) - worth
        if position and gap <= DUST * equity:
            continue
        spend = min(gap, cash, state.weight_room(symbol))
        impact = state.impact_bps(symbol, spend) if spend > 0 else None
        if impact is not None and impact > 150:
            spend //= 2
        if spend >= MIN_NOTIONAL:
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": spend,
                           "max_slippage_bps": slippage_bps(vols.get(symbol, 0.01))})
            cash -= spend
    max_orders = state.hello.get("caps", {}).get("max_orders_per_bar", 16)
    return orders[:max_orders]


def synthetic_selftest():
    hello = {
        "protocol": makefun_bars.PROTOCOL,
        "seed": "7",
        "warmup_bars": 40,
        "capital": {"quote_units": "10000000000", "quote_scale": 6},
        "caps": {"max_weight_bps": 3400, "max_orders_per_bar": 16,
                 "max_open_positions": 6},
        "symbols": [{"symbol": s, "qty_scale": 6, "price_scale": 6}
                    for s in ("RAY", "SOL", "WIF")],
    }
    drifts = {"SOL": 0.006, "WIF": 0.003, "RAY": -0.005}
    prices = {"SOL": 150.0, "WIF": 2.0, "RAY": 4.0}
    state = makefun_bars.BarsState(hello)
    seen_orders = []
    for seq in range(64):
        bars = []
        for symbol in sorted(prices):
            wobble = 1.0 + 0.0015 * math.sin(seq * 1.7 + len(symbol))
            prices[symbol] *= (1.0 + drifts[symbol]) * wobble
            close = int(prices[symbol] * 1_000_000)
            bars.append({"symbol": symbol, "o": str(close), "c": str(close),
                         "o_depth": ["500000000000"], "c_depth": ["500000000000"]})
        batch = {"type": "batch", "seq": seq, "t": seq * 3600, "bars": bars,
                 "fills": [],
                 "account": {"cash_quote_units": "10000000000",
                             "equity_quote_units": "10000000000",
                             "positions": []}}
        state.apply_batch(batch)
        seen_orders.extend(on_batch(state, batch))
    scores = {s: momentum_score(history[s]) for s in sorted(history)}
    vols = {s: hourly_vol(history[s]) for s in sorted(history)}
    targets, exposure = plan_targets(scores, vols, 0.33)
    bear_scores = {s: -abs(v) - 0.001 for s, v in scores.items()}
    bear_scores["SOL"] = 0.02
    _bear_targets, bear_exposure = plan_targets(bear_scores, vols, 0.33)
    checks = {
        "sol_outranks_ray": scores["SOL"] > scores["RAY"],
        "ray_not_targeted": "RAY" not in targets,
        "at_most_top_3": len(targets) <= TOP_N,
        "weights_within_exposure": sum(targets.values()) <= FULL_EXPOSURE + 1e-9,
        "per_name_ceiling_held": all(w <= PER_NAME_CEILING + 1e-9 for w in targets.values()),
        "regime_halving_works": abs(bear_exposure - FULL_EXPOSURE / 2) < 1e-9,
        "buys_were_placed": any(o["side"] == "buy" for o in seen_orders),
        "no_ray_buys": not any(o["side"] == "buy" and o["symbol"] == "RAY"
                               for o in seen_orders),
    }
    return checks, scores, targets, len(seen_orders)


def write_selftest_outputs():
    checks, scores, targets, order_count = synthetic_selftest()
    passed = all(checks.values())
    dossier = {
        "title": "Clean Hourly Solana Paper Bot Benchmark (Dec 23)",
        "bounty": "https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413",
        "bounty_slug": "u-luna-dev-clean-hourly-solana-06360413",
        "repo": "chenqingxu1/clean-hourly-dec23-1224",
        "protocol": "agent-fun/bars-replay/v1",
        "strategy": ("Cross-horizon (4/9/18/36h) momentum with agreement "
                     "weighting, top-3 selection, volatility-scaled sizing, "
                     "trailing exits, and exposure halving when the median "
                     "name trends down."),
        "parameters": {
            "horizons_hours": [h for h, _ in HORIZONS],
            "top_n": TOP_N,
            "rebalance_every_bars": REBALANCE_EVERY,
            "entry_score": ENTRY_SCORE,
            "exit_score": EXIT_SCORE,
            "full_exposure": FULL_EXPOSURE,
            "per_name_ceiling": PER_NAME_CEILING,
            "cooldown_bars": COOLDOWN_BARS,
        },
        "selftest": {
            "synthetic_bars": 64,
            "warmup_bars": 40,
            "orders_seen": order_count,
            "scores": {s: round(v, 6) for s, v in scores.items()},
            "targets": {s: round(w, 4) for s, w in targets.items()},
            "checks": checks,
            "passed": passed,
        },
    }
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "output")
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "dossier.json"), "w", encoding="utf-8") as fh:
        json.dump(dossier, fh, indent=2, sort_keys=True)
        fh.write("\n")
    lines = [
        "Clean Hourly Solana Paper Bot Benchmark (Dec 23)",
        "Bounty: https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413",
        "Repo: chenqingxu1/clean-hourly-dec23-1224",
        "",
        "Forward hourly SOL/USDC paper bot on bars-replay/v1. It ranks the",
        "universe by agreement-weighted 4/9/18/36h momentum damped by",
        "realised volatility, holds the top three positive names with",
        "volatility-scaled weights under the contest cap, halves total",
        "exposure when the median name trends down, sits in cash when",
        "nothing trends up, and leaves held names on a volatility-widened",
        "trailing exit or a broken score. Rebalances every four bars;",
        "exits are checked every bar. Deterministic, standard library only.",
        "",
        "Synthetic selftest (64 bars, 40 warmup): "
        + ("all checks passed." if passed else "CHECKS FAILED."),
    ]
    with open(os.path.join(out_dir, "entry.txt"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    print("selftest", "passed" if passed else "FAILED", checks)
    return 0 if passed else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv[1:]:
        raise SystemExit(write_selftest_outputs())
    makefun_bars.run(on_batch)
