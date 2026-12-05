"""Paper portfolio execution aligned with the backtest's close-signal/next-open fills."""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import time
from dataclasses import dataclass
from typing import List, Optional

from . import data as D
from . import strategies as S
from .broker import Broker
from .indicators import is_valid
from .notify import notify

log = logging.getLogger("bot")


@dataclass
class Limits:
    max_total_leverage: float = 3.0
    max_daily_loss: float = 0.05
    history_days: int = 150


def load_portfolio(path: str = "config/portfolio.json") -> dict:
    with open(path) as f:
        pf = json.load(f)
    if not pf.get("sleeves"):
        raise SystemExit(f"{path} has no sleeves: run scan_market.py first")
    return pf


class State:
    def __init__(self, path: str):
        self.path = path
        self.s = {"locks": {}, "held": {}, "opened_bar": {}, "stops": {}, "day": None,
                  "day_start_equity": None, "halted_day": None, "last_bar": {}}
        if os.path.exists(path):
            with open(path) as f:
                self.s.update(json.load(f))

    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.s, f, indent=2)
        os.replace(tmp, self.path)


@dataclass
class Decision:
    symbol: str
    strategy: str
    target: int
    stop_dist: float
    trail_dist: Optional[float]
    max_hold: int
    entry_event: int
    last_close: float
    last_ts: int


def decide(sleeve: dict, c) -> Decision:
    strat = S.get(sleeve["strategy"])
    sig = strat.signals(S.IndicatorCache(c), sleeve["params"])
    i = len(c) - 1
    return Decision(sleeve["symbol"], sleeve["strategy"], sig.target[i], sig.stop_dist[i],
                    sig.trail_dist[i] if sig.trail_dist is not None else None, sig.max_hold,
                    sig.entry_event[i] if sig.entry_event is not None else 0, c.close[i], c.ts[i])


def cycle(pf: dict, broker: Broker, state: State, limits: Limits = Limits(),
          fetch=D.fetch_bitget, fetch_prices=None, now_ms: Optional[int] = None) -> List[str]:
    """Trade the latest fully closed signal candle at the current market price.

    fetch_bitget deliberately returns CLOSED candles only. The previous implementation
    treated that last closed candle as an untraded execution candle and filled at its open,
    even though the scheduled job ran hours later. That was a historical price, not an
    executable live price. We now signal on the newest closed candle and size/execute using
    a fresh ticker quote from the current candle.
    """
    gran, risk, s = pf.get("granularity", "4H"), pf["risk"], state.s
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    today = dt.datetime.fromtimestamp(now_ms / 1000, dt.timezone.utc).strftime("%Y-%m-%d")
    step = D.GRANULARITY_MS[gran]
    execution_ts = now_ms - (now_ms % step)
    events: List[str] = []
    candles, decisions = {}, {}
    symbols = [sl["symbol"] for sl in pf["sleeves"]]

    # Load closed candles and calculate signals on the most recent completed bar.
    for sl in pf["sleeves"]:
        sym = sl["symbol"]
        c = fetch(sym, gran, limits.history_days)
        candles[sym] = c
        if not c:
            events.append(f"{sym}: no closed candles; no trading action")
            continue
        if fetch is D.fetch_bitget and not D.candles_are_recent(c, gran, now_ms):
            raise RuntimeError(f"{sym}: market candles are stale; refusing to place or close discretionary orders")
        if len(c) < 2:
            events.append(f"{sym}: insufficient closed candles; no trading action")
            continue
        decisions[sym] = decide(sl, c)

    # Fetch all current quotes in one public request. A market order must never be sized
    # or logged against the open of a candle that closed hours ago.
    if fetch_prices is None:
        rows = D.fetch_tickers()
        prices = {r["symbol"]: float(r.get("lastPr") or 0) for r in rows if r.get("symbol")}
    else:
        prices = fetch_prices(symbols)
    prices = {str(k): float(v) for k, v in prices.items() if v is not None and float(v) > 0}

    # First replay only the protection that was active during any missed, closed bars.
    # Updating a trailing stop before this replay would apply a future stop to past candles.
    for sym, c in candles.items():
        ev = broker.sync(sym, c)
        if ev:
            events.append(ev)

    # After reconciliation, tighten stops from the newest completed signal candle.
    for sl in pf["sleeves"]:
        sym = sl["symbol"]
        d = decisions.get(sym)
        pos = broker.position(sym)
        if d and pos is not None and d.trail_dist is not None and is_valid(d.trail_dist):
            ns = d.last_close - pos.side * d.trail_dist
            known = [x for x in (pos.stop, s["stops"].get(sym)) if x is not None]
            cur = (max(known) if pos.side == 1 else min(known)) if known else None
            if cur is None or (ns > cur if pos.side == 1 else ns < cur):
                broker.set_stop(sym, ns)
                s["stops"][sym] = ns
                events.append(f"{sym}: trail stop -> {ns:g}")

    equity = broker.equity()
    if s["day"] != today:
        s["day"], s["day_start_equity"] = today, equity
    if s["halted_day"] == today:
        events.append(f"trading paused for {today} (daily loss limit)")
        state.save()
        return events
    if s["day_start_equity"] and equity < s["day_start_equity"] * (1 - limits.max_daily_loss):
        for sl in pf["sleeves"]:
            sym = sl["symbol"]
            if broker.position(sym):
                broker.close(sym, prices.get(sym, candles[sym].close[-1]), "daily loss limit")
        s["halted_day"] = today
        events.append(f"DAILY LOSS LIMIT: equity {equity:.2f} < {s['day_start_equity']:.2f} - "
                      f"{limits.max_daily_loss:.0%}; all positions closed, paused until tomorrow (UTC)")
        state.save()
        return events

    # Use post-sync equity so a stop executed since the prior cycle is reflected in sizing.
    sizing_equity = broker.equity()

    def notional_open() -> float:
        total = 0.0
        for sl in pf["sleeves"]:
            p = broker.position(sl["symbol"])
            if p is not None:
                total += p.qty * prices.get(sl["symbol"], p.entry)
        return total

    for sl in pf["sleeves"]:
        sym = sl["symbol"]
        c, d = candles[sym], decisions.get(sym)
        if d is None:
            continue
        if sym not in prices:
            events.append(f"{sym}: current ticker unavailable; skipping discretionary order")
            continue
        execution_price = prices[sym]
        pos = broker.position(sym)
        lock, held = s["locks"].get(sym, 0), s["held"].get(sym, 0)
        new_bar = s["last_bar"].get(sym) != d.last_ts

        if pos is None and held:
            lock = held
            s["held"][sym] = held = 0
            events.append(f"{sym}: position closed outside the bot; side locked")

        target = d.target
        if lock and (target != lock or d.entry_event == lock):
            lock = 0
        if lock and target == lock and pos is None:
            target = 0

        if pos is not None and d.max_hold and target == pos.side:
            opened = s["opened_bar"].get(sym)
            if opened is not None and sum(1 for t in c.ts if opened <= t <= d.last_ts) >= d.max_hold:
                target, lock = 0, pos.side
        s["locks"][sym] = lock

        if not new_bar:
            continue
        if pos is not None and pos.side != target:
            broker.close(sym, execution_price, "signal")
            if broker.position(sym) is not None:
                raise RuntimeError(f"{sym}: close was not confirmed; refusing to open/reverse")
            events.append(f"{sym}: CLOSE {'long' if pos.side == 1 else 'short'} @market {execution_price:g} ({sl['strategy']})")
            s["held"][sym] = 0
            pos = None

        if pos is None and target != 0:
            if not (is_valid(d.stop_dist) and d.stop_dist > 0 and execution_price > 0):
                events.append(f"{sym}: skipped entry; invalid stop distance or execution price")
            else:
                qty = sizing_equity * risk["risk_pct"] / d.stop_dist
                qty = min(qty, sizing_equity * risk["max_leverage"] / execution_price)
                room = max(limits.max_total_leverage * sizing_equity - notional_open(), 0.0)
                qty = min(qty, room / execution_price)
                qty = broker.round_qty(sym, qty, execution_price)
                if qty <= 0:
                    events.append(f"{sym}: wanted {'long' if target == 1 else 'short'} but size is below minimum / leverage cap")
                else:
                    stop = execution_price - target * d.stop_dist
                    broker.prepare(sym, int(risk["max_leverage"]))
                    opened = broker.open(sym, target, qty, execution_price, stop, execution_ts)
                    actual = broker.position(sym)
                    if opened is None or actual is None or actual.side != target:
                        raise RuntimeError(f"{sym}: entry was not confirmed by broker; refusing to assume a position exists")
                    s["held"][sym] = actual.side
                    s["opened_bar"][sym] = execution_ts
                    s["stops"][sym] = stop
                    events.append(f"{sym}: OPEN {'LONG' if target == 1 else 'SHORT'} {actual.qty:g} @market {execution_price:g} "
                                  f"stop {stop:g} ({sl['strategy']} {json.dumps(sl['params'])})")
        s["last_bar"][sym] = d.last_ts

    state.save()
    return events

def describe(pf: dict, fetch=D.fetch_bitget, history_days: int = 150) -> List[dict]:
    """Read-only view of the latest fully closed candle's signals."""
    out = []
    for sl in pf["sleeves"]:
        c = fetch(sl["symbol"], pf.get("granularity", "4H"), history_days)
        d = decide(sl, c)
        out.append({"symbol": d.symbol, "strategy": d.strategy, "params": sl["params"],
                    "target": {1: "long", -1: "short", 0: "flat"}[d.target],
                    "stop_if_entering_now": None if not is_valid(d.stop_dist) else d.last_close - d.target * d.stop_dist
                    if d.target else None, "last_close": d.last_close,
                    "last_candle_utc": dt.datetime.fromtimestamp(d.last_ts / 1000, dt.timezone.utc).isoformat()})
    return out


def report(events: List[str], broker: Broker) -> None:
    for e in events:
        log.info(e)
    if events:
        notify(f"[new_BOT {broker.name}] equity {broker.equity():.2f}\n" + "\n".join(events))
