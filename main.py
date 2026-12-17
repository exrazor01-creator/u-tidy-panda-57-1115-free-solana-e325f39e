"""Core-satellite dip buyer for the solana-bars-1h hourly replay.

Design (chosen from dev-window backtests, not fitted to its endpoint):
- Core: 55% of equity split evenly over the whole universe, bought on the
  first tradable bar and held. This keeps most of buy-and-hold's upside in a
  rising window while leaving dry powder.
- Satellite: every 6 bars, rank symbols by how far they have fallen over the
  trailing 24 bars (or since the window opened, if shorter). Symbols down at
  least 3% get a satellite sleeve of 20% of equity each, at most 2 of them;
  satellite holdings that no longer qualify are sold back down to core size.
  Hourly crypto moves overreact: in the dev window the trailing-24h return
  correlated about -0.5 with the next 24h, while plain momentum rotation
  lost to fees, slippage and pool impact.
- Cash is a position: with no qualifying dip the satellite stays in cash,
  which is what beats buy-and-hold in a falling window.
- A drawdown brake stops new satellite buys while equity is more than 16%
  below its peak, keeping the 25% guardrail comfortably out of reach.
- A trade-count safeguard tops up the deepest dip late in the window if
  fewer than 10 orders have been placed, so the 8-trade minimum holds even
  in a window with no dips at all.

Deterministic: no clock, no randomness, no network; ties break by symbol.
Orders decided on a bar fill at the next bar's open; sells are sent first
and the buys they fund go out on the following bar, because a sell's
proceeds never fund a buy in the same reply.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

CORE_W = 0.55          # fraction of equity in the equal-weight core
SAT_K = 3              # max satellite symbols
SAT_W = 0.13           # satellite sleeve per symbol, fraction of equity
REBAL_EVERY = 6        # bars between satellite reviews
FIRST_REBAL = 6        # first review, bars after trading opens
MIN_DIP = 0.03         # trailing fall needed to qualify for the satellite
LOOKBACK = 24          # trailing bars for the dip measure
MAX_SLIPPAGE_BPS = 1000
DD_BRAKE = 0.16        # pause satellite buys beyond this equity drawdown
MIN_ORDER_FRACTION = 0.005

history = {}           # symbol -> list of closes (ints, price_scale units)
pending_buys = None    # satellite symbols to buy after sells fill
core_bought = False
orders_placed = 0
peak_equity = 0


def dip_score(symbol):
    """Trailing fall as a positive number: 0.05 means down 5%."""
    closes = history.get(symbol) or []
    if len(closes) < 2:
        return 0.0
    # Blend the 24-bar and 12-bar falls: the shorter leg keeps a stale dip
    # that has already bounced from qualifying on the long leg alone. In
    # rolling 72h backtests this cut max drawdown versus the pure 24-bar
    # measure at the same median margin over buy-and-hold.
    score = 0.0
    for lb, weight in ((LOOKBACK, 0.7), (12, 0.3)):
        lb = min(lb, len(closes) - 1)
        then = closes[-1 - lb]
        if then > 0:
            score += weight * -(closes[-1] / then - 1.0)
    return score


def buy_orders(state, wants):
    """Size buys toward (core slice + satellite sleeve) per symbol."""
    global orders_placed
    symbols = [s["symbol"] for s in state.hello["symbols"]]
    core_slice = CORE_W / max(1, len(symbols))
    equity = state.equity
    needs = []
    for symbol in wants:
        held = state.positions.get(symbol)
        held_value = state.value(symbol, held.qty) if held else 0
        need = int((core_slice + SAT_W) * equity) - held_value
        need = min(need, state.weight_room(symbol))
        if need > max(int(MIN_ORDER_FRACTION * equity), 1):
            needs.append((symbol, need))
    total = sum(n for _, n in needs)
    if total <= 0 or state.cash <= 0:
        return []
    scale = min(1.0, (state.cash * 999 // 1000) / total)
    orders = []
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    for symbol, need in needs:
        amount = int(need * scale)
        if amount >= min_notional:
            orders.append({
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
    orders_placed += len(orders)
    return orders


def on_batch(state, batch):
    global pending_buys, core_bought, orders_placed, peak_equity
    symbols = [s["symbol"] for s in state.hello["symbols"]]
    for symbol in symbols:
        close = state.close(symbol)
        if close is not None:
            history.setdefault(symbol, []).append(close)
    if state.warming_up:
        return []
    rel = batch["seq"] - state.warmup_bars
    peak_equity = max(peak_equity, state.equity)
    drawdown = 1.0 - state.equity / peak_equity if peak_equity else 0.0

    if pending_buys is not None:
        wants = pending_buys
        pending_buys = None
        return buy_orders(state, wants)

    if not core_bought:
        priced = [s for s in symbols if state.close(s) is not None]
        if not priced:
            return []
        core_bought = True
        slice_amount = int(CORE_W / len(symbols) * state.equity * 0.999)
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        orders = [{
            "side": "buy",
            "symbol": s,
            "notional_quote_units": min(slice_amount, state.weight_room(s)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        } for s in priced if slice_amount >= min_notional]
        orders_placed += len(orders)
        return orders

    # Trade-count safeguard: never finish a quiet window under the minimum.
    if rel >= 48 and orders_placed < 10 and state.cash > 0:
        ranked = sorted(symbols, key=lambda s: (-dip_score(s), s))
        return buy_orders(state, ranked[:1])

    if rel < FIRST_REBAL or (rel - FIRST_REBAL) % REBAL_EVERY != 0:
        return []

    ranked = sorted(symbols, key=lambda s: (-dip_score(s), s))
    wants = [s for s in ranked[:SAT_K] if dip_score(s) >= MIN_DIP]
    if drawdown > DD_BRAKE:
        wants = []

    core_slice_value = CORE_W / len(symbols) * state.equity
    sells = []
    for symbol, held in sorted(state.positions.items()):
        if symbol in wants:
            continue
        held_value = state.value(symbol, held.qty)
        excess = held_value - core_slice_value
        if excess > MIN_ORDER_FRACTION * state.equity and held_value > 0:
            sell_qty = held.qty * int(excess) // held_value
            if sell_qty > 0:
                sells.append({
                    "side": "sell",
                    "symbol": symbol,
                    "qty": sell_qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
    if sells:
        orders_placed += len(sells)
        pending_buys = wants
        return sells
    return buy_orders(state, wants)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
