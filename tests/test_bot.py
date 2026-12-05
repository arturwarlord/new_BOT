import base64
import hashlib
import hmac
import json
import math
import os
import tempfile
import unittest

from bot import indicators as ind
from bot import strategies as S
from unittest import mock

from bot.broker import BitgetBroker, BitgetError, BitgetUncertainOrderError, PaperBroker, Pos
from bot.data import Candles, synthetic
from bot.engine import Costs, Risk, Signals, compute_metrics, run
from bot.scanner import Filters, portfolio_curve, rank, select
from bot.trader import Decision, Limits, State, cycle
from bot.walkforward import AUTO, fold_bounds, walk_forward

ZERO = Costs(fee_rate=0.0, slippage_rate=0.0)
NaN = float("nan")


def align_4h(c):
    step = 4 * 3_600_000
    offset = (-c.ts[0]) % step
    c.ts = [t + offset for t in c.ts]
    return c


def candles_from_close(close):
    n = len(close)
    open_ = [close[0]] + close[:-1]
    return Candles(list(range(n)), open_, [max(o, c) + 0.5 for o, c in zip(open_, close)],
                   [min(o, c) - 0.5 for o, c in zip(open_, close)], list(close), [1.0] * n)


class IndicatorTests(unittest.TestCase):
    def test_ema_sma_of_constant(self):
        self.assertTrue(all(abs(x - 5) < 1e-12 for x in ind.ema([5.0] * 30, 10)[9:]))
        self.assertTrue(all(abs(x - 5) < 1e-12 for x in ind.sma([5.0] * 30, 10)[9:]))
        self.assertTrue(math.isnan(ind.sma([5.0] * 30, 10)[8]))

    def test_prior_extremes_exclude_current_bar_and_match_naive(self):
        v = [1, 2, 3, 10, 4]
        self.assertEqual(ind.prior_highest(v, 3)[3], 3)
        self.assertEqual(ind.prior_highest(v, 3)[4], 10)
        self.assertEqual(ind.prior_lowest(v, 3)[3], 1)
        c = synthetic(500, seed=1)
        fast = ind.prior_highest(c.high, 20)
        for i in range(20, 500):
            self.assertEqual(fast[i], max(c.high[i - 20:i]))

    def test_rsi_adx_ranges(self):
        c = synthetic(800, seed=3)
        for x in ind.rsi(c.close, 14) + ind.adx(c.high, c.low, c.close, 14):
            if x == x:
                self.assertTrue(0 <= x <= 100)

    def test_rsi_extremes(self):
        self.assertAlmostEqual(ind.rsi([float(i) for i in range(1, 60)], 14)[-1], 100.0)

    def test_supertrend_follows_trend(self):
        up = candles_from_close([100 + i for i in range(200)])
        _, d = ind.supertrend(up.high, up.low, up.close, 10, 3.0)
        self.assertEqual(d[-1], 1)

    def test_indicators_are_causal(self):
        c = synthetic(600, seed=8)
        cut = 400
        short = c.slice(0, cut)
        for f in (lambda x: ind.atr(x.high, x.low, x.close, 14), lambda x: ind.adx(x.high, x.low, x.close, 14),
                  lambda x: ind.rsi(x.close, 14), lambda x: ind.supertrend(x.high, x.low, x.close, 10, 3)[0]):
            a, b = f(c)[:cut], f(short)
            for i in range(cut):
                if a[i] == a[i]:
                    self.assertAlmostEqual(a[i], b[i], places=9)


class EngineTests(unittest.TestCase):
    def test_no_lookahead_for_every_strategy(self):
        a = synthetic(1500, seed=11, drift=0.0005)
        b = synthetic(1500, seed=11, drift=0.0005)
        m = 1100
        for i in range(m + 1, 1500):
            b.open[i] *= 1.3; b.high[i] *= 1.5; b.low[i] *= 0.7; b.close[i] *= 1.2
        for name, st in S.STRATEGIES.items():
            p = st.default()
            ra = run(a, st.signals(S.IndicatorCache(a), p), Costs(), close_at_end=False)
            rb = run(b, st.signals(S.IndicatorCache(b), p), Costs(), close_at_end=False)
            for i in range(m):
                self.assertAlmostEqual(ra.equity[i], rb.equity[i], places=6, msg=f"{name} bar {i}")

    def test_stop_gap_fills_at_open_and_locks_side(self):
        c = candles_from_close([100.0 + i for i in range(60)])
        c.open[50], c.high[50], c.low[50], c.close[50] = 70.0, 71.0, 65.0, 68.0
        sig = Signals([1] * 60, [2.0] * 60)
        res = run(c, sig, ZERO)
        stops = [t for t in res.trades if t.reason == "stop"]
        self.assertEqual(len(stops), 1)
        self.assertLessEqual(stops[0].exit_price, 70.0)
        self.assertEqual(len(res.trades), 1, "must not re-enter the same side while the target is unchanged")

    def test_entry_event_rearms_after_stop(self):
        c = candles_from_close([100.0 + i for i in range(60)])
        c.open[30], c.high[30], c.low[30], c.close[30] = 80.0, 81.0, 79.0, 80.0
        ev = [0] * 60
        ev[40] = 1
        res = run(c, Signals([1] * 60, [2.0] * 60, entry_event=ev), ZERO)
        self.assertEqual(len(res.trades), 2)
        self.assertEqual(res.trades[1].entry_i, 41)

    def test_risk_sizing(self):
        c = candles_from_close([100.0] * 10 + [100.0 - i for i in range(1, 30)])
        res = run(c, Signals([1] * 39, [5.0] * 39), ZERO, Risk(0.01, 100), initial_equity=10_000)
        loss = -res.trades[0].pnl
        self.assertAlmostEqual(loss, 100.0, delta=1.0)  # 1% of equity at the stop

    def test_leverage_cap(self):
        c = candles_from_close([100.0] * 20)
        res = run(c, Signals([1] * 20, [1.0] * 20), ZERO, Risk(0.5, 2.0), close_at_end=False)
        self.assertLessEqual(res.open_position.qty * 100.0, 2.0 * 10_000 + 1e-6)

    def test_funding_charged_to_longs(self):
        c = candles_from_close([100.0] * 50)
        sig = Signals([1] * 50, [10.0] * 50)
        free = run(c, sig, ZERO).equity[-1]
        paid = run(c, sig, ZERO, funding=[0.001] * 50).equity[-1]
        self.assertLess(paid, free)

    def test_max_hold_exits(self):
        c = candles_from_close([100.0] * 80)
        res = run(c, Signals([1] * 80, [5.0] * 80, max_hold=10), ZERO)
        self.assertEqual(res.trades[0].exit_i - res.trades[0].entry_i, 10)
        self.assertEqual(len(res.trades), 1)

    def test_costs_only_hurt(self):
        c = synthetic(3000, seed=9)
        st = S.get("donchian")
        sig = st.signals(S.IndicatorCache(c), st.default())
        self.assertLessEqual(run(c, sig, Costs()).equity[-1], run(c, sig, ZERO).equity[-1])

    def test_trend_strategies_profit_in_strong_uptrend(self):
        c = synthetic(3000, seed=5, drift=0.003, vol=0.01)
        k = S.IndicatorCache(c)
        for name in ("donchian", "ema_trend", "supertrend", "tsmom"):
            st = S.get(name)
            res = run(c, st.signals(k, st.default()), ZERO, start=S.warmup_bars())
            self.assertGreater(res.equity[-1], res.equity[0], name)

    def test_metrics_bounds(self):
        c = synthetic(3000, seed=4)
        st = S.get("mean_reversion")
        m = compute_metrics(run(c, st.signals(S.IndicatorCache(c), st.default()), Costs()), 2190)
        self.assertTrue(0 <= m.max_drawdown <= 1 and 0 <= m.exposure <= 1)


class WalkForwardTests(unittest.TestCase):
    def test_fold_bounds_tile_the_future(self):
        f = fold_bounds(5000, 600, 2190, 540)
        for a, b in zip(f, f[1:]):
            self.assertEqual(b[1], a[2])
        self.assertLessEqual(f[-1][2], 5000)
        self.assertLess(5000 - f[-1][2], 180)
        g = fold_bounds(5200, 600, 2190, 540)
        self.assertEqual(g[-1][2], 5200)

    def test_walk_forward_shapes(self):
        c = synthetic(5000, seed=21)
        wf = walk_forward(c, 2190, names=["donchian", "tsmom"])
        self.assertEqual(set(wf), {"donchian", "tsmom", AUTO})
        for r in wf.values():
            self.assertEqual(len(r.oos_ts), len(r.oos_equity))
            self.assertEqual(len(r.fold_returns), len(fold_bounds(5000, 600, 2190, 540)))
            self.assertTrue(all(t2 > t1 for t1, t2 in zip(r.oos_ts, r.oos_ts[1:])))

    def test_grids_valid(self):
        for st in S.STRATEGIES.values():
            self.assertTrue(st.grid())
            for p in st.grid():
                self.assertEqual(set(p), set(st.default()))


class ScannerTests(unittest.TestCase):
    def test_select_respects_filters_and_one_per_symbol(self):
        results = []
        for i, sym in enumerate(["AAA", "BBB"]):
            c = synthetic(5000, seed=30 + i, drift=0.002, vol=0.01)
            results.append({"symbol": sym, "wf": walk_forward(c, 2190, names=["tsmom", "donchian"])})
        ranked = rank(results, 2190, Filters(min_sharpe=-99, min_positive_folds=0, min_trades=0,
                                              max_drawdown=1, min_folds=0))
        chosen = select(ranked, 5, Filters(max_correlation=1.0))
        self.assertEqual(len({c["symbol"] for c in chosen}), len(chosen))
        ts, eq = portfolio_curve(chosen)
        self.assertEqual(len(eq), len(ts) + 1)


class PortfolioCurveTests(unittest.TestCase):
    @staticmethod
    def sleeve(rets, exposure):
        from bot.walkforward import StrategyWF
        ts, eq = [0], [1.0]
        for i, r in enumerate(rets, 1):
            ts.append(i * 4 * 3_600_000)
            eq.append(eq[-1] * (1 + r))
        return {"_wf": StrategyWF("x", ts, eq, [], [], 0, None, 0.0, [exposure] * len(ts))}

    def test_leverage_cap_scales_returns(self):
        a, b = self.sleeve([0.01] * 5, 2.0), self.sleeve([0.01] * 5, 2.0)
        _, free = portfolio_curve([a, b])
        _, capped = portfolio_curve([a, b], max_total_leverage=3.0)
        self.assertAlmostEqual(free[1], 1.02)
        self.assertAlmostEqual(capped[1], 1 + 0.02 * 3 / 4)

    def test_daily_loss_halts_until_next_day(self):
        a = self.sleeve([-0.06, 0.05, 0.05, 0.05, 0.05, 0.05, 0.05, 0.05], 1.0)
        ts, eq = portfolio_curve([a], max_daily_loss=0.05)
        self.assertAlmostEqual(eq[1], 0.94)
        day = [i for i, t in enumerate(ts, 1) if t // 86_400_000 == 0]
        self.assertTrue(all(abs(eq[i] - 0.94) < 1e-12 for i in day))
        self.assertGreater(eq[-1], 0.94)

    def test_cutoff_stats_ignore_later_folds(self):
        c = synthetic(5000, seed=21)
        wf = walk_forward(c, 2190, names=["tsmom"])["tsmom"]
        cut = wf.fold_end_ts[1] + 1
        st = wf.stats(2190, cut)
        self.assertEqual(st["folds"], 2)
        self.assertEqual(st["oos_trades"], sum(wf.fold_trades[:2]))
        self.assertEqual(len(wf.oos_exposure), len(wf.oos_ts))


class TraderTests(unittest.TestCase):
    def _portfolio(self):
        return {"granularity": "4H", "risk": {"risk_pct": 0.01, "max_leverage": 2.0},
                "sleeves": [{"symbol": "AAA", "strategy": "tsmom", "params": S.get("tsmom").default()}]}

    def test_cycle_uses_latest_closed_signal_and_live_quote_not_old_bar_open(self):
        up = align_4h(synthetic(1200, seed=5, drift=0.003, vol=0.01))
        quote = up.close[999] * 1.002
        now = up.ts[1000] + 120_000
        with tempfile.TemporaryDirectory() as d:
            broker = PaperBroker(os.path.join(d, "acct.json"), 10_000, ZERO)
            state = State(os.path.join(d, "state.json"))
            ev = cycle(self._portfolio(), broker, state, Limits(),
                       fetch=lambda s, g, n: up.slice(0, 1000),
                       fetch_prices=lambda syms: {"AAA": quote}, now_ms=now)
            pos = broker.position("AAA")
            self.assertIsNotNone(pos, ev)
            self.assertEqual(pos.side, 1)
            self.assertAlmostEqual(pos.entry, quote, places=8)
            self.assertEqual(state.s["opened_bar"]["AAA"], up.ts[1000])
            self.assertLess(pos.stop, pos.entry)

    def test_cycle_is_idempotent_for_same_signal_candle(self):
        up = align_4h(synthetic(1200, seed=5, drift=0.003, vol=0.01))
        quote = up.close[999] * 1.002
        now = up.ts[1000] + 120_000
        with tempfile.TemporaryDirectory() as d:
            broker = PaperBroker(os.path.join(d, "acct.json"), 10_000, ZERO)
            state = State(os.path.join(d, "state.json"))
            fetch = lambda s, g, n: up.slice(0, 1000)
            prices = lambda syms: {"AAA": quote}
            cycle(self._portfolio(), broker, state, Limits(), fetch=fetch, fetch_prices=prices, now_ms=now)
            history_len = len(broker.s["history"])
            events = cycle(self._portfolio(), broker, state, Limits(), fetch=fetch, fetch_prices=prices, now_ms=now)
            self.assertEqual(len(broker.s["history"]), history_len)
            self.assertFalse(any("OPEN" in e for e in events))

    def test_entry_candle_is_checked_after_it_closes(self):
        up = align_4h(synthetic(1200, seed=5, drift=0.003, vol=0.01))
        first = up.slice(0, 1000)
        now = up.ts[1000] + 120_000
        with tempfile.TemporaryDirectory() as d:
            broker = PaperBroker(os.path.join(d, "acct.json"), 10_000, ZERO)
            state = State(os.path.join(d, "state.json"))
            cycle(self._portfolio(), broker, state, Limits(),
                  fetch=lambda s, g, n: first,
                  fetch_prices=lambda syms: {"AAA": up.close[999]}, now_ms=now)
            pos = broker.position("AAA")
            self.assertIsNotNone(pos)

            # The entry candle is only available as a complete OHLC bar on the next cycle.
            completed_entry = up.slice(0, 1001)
            completed_entry.low[-1] = pos.stop * 0.5
            completed_entry.open[-1] = completed_entry.close[-1] = pos.stop * 0.9
            events = cycle(self._portfolio(), broker, state, Limits(),
                           fetch=lambda s, g, n: completed_entry,
                           fetch_prices=lambda syms: {"AAA": up.close[1000]},
                           now_ms=up.ts[1001] + 120_000)
            self.assertIsNone(broker.position("AAA"), events)
            self.assertEqual(state.s["locks"]["AAA"], 1)
            self.assertLess(broker.equity(), 10_000)

    def test_replays_missed_bars_before_tightening_trailing_stop(self):
        c = candles_from_close([100.0] * 5)
        step = 4 * 3_600_000
        offset = (-c.ts[0]) % step
        c.ts = [t + offset for t in c.ts]
        c.low[-1] = 92.0  # below the new 95 stop, but above the old 90 stop
        with tempfile.TemporaryDirectory() as d:
            broker = PaperBroker(os.path.join(d, "acct.json"), 10_000, ZERO)
            broker.open("AAA", 1, 1.0, 100.0, 90.0, c.ts[0] - 1)
            state = State(os.path.join(d, "state.json"))
            state.s["held"]["AAA"] = 1
            state.s["opened_bar"]["AAA"] = c.ts[0] - 1
            state.s["stops"]["AAA"] = 90.0
            state.s["last_bar"]["AAA"] = c.ts[-2]
            decision = Decision("AAA", "stub", 1, 10.0, 5.0, 0, 0, 100.0, c.ts[-1])
            with mock.patch("bot.trader.decide", return_value=decision):
                cycle(self._portfolio(), broker, state, Limits(),
                      fetch=lambda s, g, n: c,
                      fetch_prices=lambda syms: {"AAA": 100.0},
                      now_ms=c.ts[-1] + step + 120_000)
            pos = broker.position("AAA")
            self.assertIsNotNone(pos)
            self.assertAlmostEqual(pos.stop, 95.0)

    def test_cycle_skips_entry_when_quote_is_missing(self):
        up = align_4h(synthetic(1200, seed=5, drift=0.003, vol=0.01))
        with tempfile.TemporaryDirectory() as d:
            broker = PaperBroker(os.path.join(d, "acct.json"), 10_000, ZERO)
            state = State(os.path.join(d, "state.json"))
            events = cycle(self._portfolio(), broker, state, Limits(),
                           fetch=lambda s, g, n: up.slice(0, 1000),
                           fetch_prices=lambda syms: {},
                           now_ms=up.ts[1000] + 120_000)
            self.assertIsNone(broker.position("AAA"))
            self.assertTrue(any("ticker unavailable" in e for e in events))


class BitgetBrokerTests(unittest.TestCase):
    ENV = {"BITGET_API_KEY": "k", "BITGET_API_SECRET": "s3cret", "BITGET_API_PASSPHRASE": "p"}

    def test_requires_keys(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(BitgetError):
                BitgetBroker()

    def test_signed_request_and_demo_header(self):
        seen = {}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"code": "00000", "data": [{"marginCoin": "USDT", "usdtEquity": "123.4"}]}).encode()

        def fake_urlopen(req, timeout=0):
            seen["req"] = req
            return Resp()

        with mock.patch.dict(os.environ, self.ENV, clear=True), \
                mock.patch("urllib.request.urlopen", fake_urlopen):
            b = BitgetBroker(demo=True)
            self.assertEqual(b.equity(), 123.4)
        req = seen["req"]
        h = {k.lower(): v for k, v in req.header_items()}
        self.assertEqual(h["paptrading"], "1")
        path = "/api/v2/mix/account/accounts?productType=USDT-FUTURES"
        self.assertTrue(req.full_url.endswith(path))
        expect = base64.b64encode(hmac.new(b"s3cret", (h["access-timestamp"] + "GET" + path).encode(),
                                           hashlib.sha256).digest()).decode()
        self.assertEqual(h["access-sign"], expect)


    def test_accepted_entry_without_visible_position_requires_manual_reconciliation(self):
        with mock.patch.dict(os.environ, self.ENV, clear=True):
            b = BitgetBroker(demo=True)
        b._price = lambda symbol, price: f"{price:.2f}"
        with mock.patch.object(b, "_request", return_value={"orderId": "entry-1"}), \
                mock.patch.object(b, "position", return_value=None), \
                mock.patch("bot.broker.time.sleep"):
            with self.assertRaises(BitgetUncertainOrderError) as ctx:
                b.open("BTCUSDT", 1, 0.01, 60000, 59000)
        self.assertEqual(ctx.exception.symbol, "BTCUSDT")
        self.assertTrue(ctx.exception.client_oid.startswith("nb-"))

    def test_ambiguous_close_transport_failure_requires_manual_reconciliation(self):
        position = Pos(1, 0.01, 60000, 59000)
        with mock.patch.dict(os.environ, self.ENV, clear=True):
            b = BitgetBroker(demo=True)
        with mock.patch.object(b, "position", return_value=position), \
                mock.patch.object(b, "_request", side_effect=TimeoutError("read timed out")):
            with self.assertRaises(BitgetUncertainOrderError) as ctx:
                b.close("BTCUSDT", 60000, "signal")
        self.assertEqual(ctx.exception.symbol, "BTCUSDT")
        self.assertTrue(ctx.exception.client_oid.startswith("nb-"))

    def test_server_error_during_entry_submission_is_ambiguous(self):
        with mock.patch.dict(os.environ, self.ENV, clear=True):
            b = BitgetBroker(demo=True)
        b._price = lambda symbol, price: f"{price:.2f}"
        with mock.patch.object(b, "_request", side_effect=BitgetError("HTTP 502 Bad Gateway")):
            with self.assertRaises(BitgetUncertainOrderError):
                b.open("BTCUSDT", 1, 0.01, 60000, 59000)

    def test_ambiguous_entry_transport_failure_requires_manual_reconciliation(self):
        with mock.patch.dict(os.environ, self.ENV, clear=True):
            b = BitgetBroker(demo=True)
        b._price = lambda symbol, price: f"{price:.2f}"
        with mock.patch.object(b, "_request", side_effect=TimeoutError("read timed out")):
            with self.assertRaises(BitgetUncertainOrderError):
                b.open("BTCUSDT", 1, 0.01, 60000, 59000)

    def test_prepare_failure_is_fatal(self):
        with mock.patch.dict(os.environ, self.ENV, clear=True):
            b = BitgetBroker(demo=True)
        with mock.patch.object(b, "_request", side_effect=BitgetError("leverage rejected")):
            with self.assertRaises(BitgetError):
                b.prepare("BTCUSDT", 2)

    def test_close_keeps_exchange_stop_when_reduce_only_close_is_not_confirmed(self):
        position_row = {"symbol": "BTCUSDT", "total": "0.01", "holdSide": "long",
                        "openPriceAvg": "60000", "stopLoss": "59000"}
        with mock.patch.dict(os.environ, self.ENV, clear=True):
            b = BitgetBroker(demo=True)
        calls = []
        def request(method, path, params=None, body=None):
            calls.append((method, path, body))
            if method == "GET" and path.endswith("all-position"):
                return [position_row]
            if method == "POST" and path.endswith("place-order"):
                return {"orderId": "close-1"}
            raise AssertionError(f"unexpected request: {method} {path}")
        with mock.patch.object(b, "_request", side_effect=request), mock.patch("bot.broker.time.sleep"):
            with self.assertRaises(BitgetError):
                b.close("BTCUSDT", 60000, "test")
        paths = [p for _, p, _ in calls]
        self.assertIn("/api/v2/mix/order/place-order", paths)
        self.assertNotIn("/api/v2/mix/order/cancel-plan-order", paths)

    def test_set_stop_requires_confirmed_exchange_protection_when_no_stop_exists(self):
        with mock.patch.dict(os.environ, self.ENV, clear=True):
            b = BitgetBroker(demo=True)
        b._positions = {"BTCUSDT": Pos(1, 0.01, 60000, None)}
        b._price = lambda symbol, price: f"{price:.2f}"
        calls = []
        def request(method, path, params=None, body=None):
            calls.append((method, path, body))
            if method == "POST" and path.endswith("place-tpsl-order"):
                return {"orderId": "stop-2"}
            if method == "GET" and path.endswith("orders-plan-pending"):
                return {"entrustedList": []}
            raise AssertionError(f"unexpected request: {method} {path}")
        with mock.patch.object(b, "_request", side_effect=request), mock.patch("bot.broker.time.sleep"):
            with self.assertRaises(BitgetUncertainOrderError) as ctx:
                b.set_stop("BTCUSDT", 59000)
        self.assertEqual(ctx.exception.symbol, "BTCUSDT")
        placed = next(body for _, path, body in calls if path.endswith("place-tpsl-order"))
        self.assertTrue(placed["clientOid"].startswith("nb-"))
        self.assertEqual(placed["planType"], "pos_loss")

    def test_set_stop_amends_live_stop_without_cancel_gap(self):
        with mock.patch.dict(os.environ, self.ENV, clear=True):
            b = BitgetBroker(demo=True)
        b._positions = {"BTCUSDT": Pos(1, 0.01, 60000, 59000)}
        b._price = lambda symbol, price: f"{price:.2f}"
        calls = []
        def request(method, path, params=None, body=None):
            calls.append((method, path, body))
            if method == "GET" and path.endswith("orders-plan-pending"):
                return {"entrustedList": [{"symbol": "BTCUSDT", "planType": "pos_loss",
                                            "planStatus": "live", "orderId": "stop-1",
                                            "triggerPrice": "59000"}]}
            if method == "POST" and path.endswith("modify-tpsl-order"):
                return {"orderId": "stop-1"}
            raise AssertionError(f"unexpected request: {method} {path}")
        with mock.patch.object(b, "_request", side_effect=request):
            b.set_stop("BTCUSDT", 59500)
        paths = [p for _, p, _ in calls]
        self.assertIn("/api/v2/mix/order/modify-tpsl-order", paths)
        self.assertNotIn("/api/v2/mix/order/cancel-plan-order", paths)
        amended = next(body for _, p, body in calls if p.endswith("modify-tpsl-order"))
        self.assertEqual(amended["orderId"], "stop-1")
        self.assertEqual(amended["triggerPrice"], "59500.00")
        self.assertEqual(amended["size"], "")

    def test_live_preflight_passes_only_with_cross_one_way_and_empty_product(self):
        with mock.patch.dict(os.environ, self.ENV, clear=True):
            b = BitgetBroker(demo=False)
        calls = []

        def request(method, path, params=None, body=None):
            calls.append((method, path, body))
            if method != "GET":
                raise AssertionError("live preflight must only issue GET requests")
            if path.endswith("/account/account"):
                return {"marginMode": "crossed", "posMode": "one_way_mode"}
            if path.endswith("/all-position"):
                return []
            if path.endswith("/orders-pending") or path.endswith("/orders-plan-pending"):
                return {"entrustedList": []}
            raise AssertionError(f"unexpected endpoint {path}")

        with mock.patch.object(b, "_request", side_effect=request):
            b.assert_live_ready(["BTCUSDT", "ETHUSDT"])

        self.assertTrue(calls)
        self.assertTrue(all(method == "GET" for method, _, _ in calls))
        self.assertEqual(len([1 for _, path, _ in calls if path.endswith("/account/account")]), 2)

    def test_live_preflight_blocks_hedge_mode(self):
        with mock.patch.dict(os.environ, self.ENV, clear=True):
            b = BitgetBroker(demo=False)

        def request(method, path, params=None, body=None):
            if path.endswith("/account/account"):
                return {"marginMode": "crossed", "posMode": "hedge_mode"}
            raise AssertionError("must fail immediately after mode mismatch")

        with mock.patch.object(b, "_request", side_effect=request):
            with self.assertRaisesRegex(BitgetError, "one-way"):
                b.assert_live_ready(["BTCUSDT"])

    def test_live_preflight_blocks_any_product_position(self):
        with mock.patch.dict(os.environ, self.ENV, clear=True):
            b = BitgetBroker(demo=False)

        def request(method, path, params=None, body=None):
            if path.endswith("/account/account"):
                return {"marginMode": "crossed", "posMode": "one_way_mode"}
            if path.endswith("/all-position"):
                return [{"symbol": "SOLUSDT", "total": "1", "holdSide": "long",
                         "openPriceAvg": "100", "stopLoss": "90"}]
            raise AssertionError(f"unexpected endpoint {path}")

        with mock.patch.object(b, "_request", side_effect=request):
            with self.assertRaisesRegex(BitgetError, "open USDT-Futures positions"):
                b.assert_live_ready(["BTCUSDT"])

    def test_live_preflight_blocks_pending_orders(self):
        with mock.patch.dict(os.environ, self.ENV, clear=True):
            b = BitgetBroker(demo=False)

        def request(method, path, params=None, body=None):
            if path.endswith("/account/account"):
                return {"marginMode": "crossed", "posMode": "one_way_mode"}
            if path.endswith("/all-position"):
                return []
            if path.endswith("/orders-pending"):
                return {"entrustedList": [{"symbol": "SOLUSDT", "orderId": "not-printed"}]}
            raise AssertionError(f"unexpected endpoint {path}")

        with mock.patch.object(b, "_request", side_effect=request):
            with self.assertRaisesRegex(BitgetError, "pending USDT-Futures orders"):
                b.assert_live_ready(["BTCUSDT"])


class DashboardTests(unittest.TestCase):
    def test_renders_with_and_without_data(self):
        import dashboard as dash
        empty = dash.build({}, {}, {}, {"balance": 10_000.0, "positions": {}, "marks": {}, "history": []}, [])
        self.assertIn("Закрытых сделок пока нет", empty)
        day = 86_400_000
        curve = [[i * day, 1 + 0.002 * i + 0.01 * ((-1) ** i)] for i in range(60)]
        acc = {"balance": 10_050.0, "marks": {"BTCUSDT": 110.0},
               "positions": {"BTCUSDT": {"side": 1, "qty": 2.0, "entry": 100.0, "stop": 95.0}},
               "history": [{"t": 1000, "symbol": "ETHUSDT", "action": "open", "side": -1, "qty": 1.0, "price": 50.0,
                            "fee": 0.1},
                           {"t": 2000, "symbol": "ETHUSDT", "action": "close", "price": 40.0, "pnl": 9.9, "fee": 0.1}]}
        pf = {"sleeves": [{"symbol": "BTCUSDT", "strategy": "tsmom", "params": {}, "oos": {"oos_sharpe": 1.0}}],
              "holdout_check": {"return": 0.1, "sleeves": ["BTCUSDT:tsmom"]}}
        scan = {"ranking": [{"symbol": "BTCUSDT", "strategy": "tsmom", "oos_sharpe": 1.2, "eligible": True}]}
        curves = {"holdout": curve, "portfolio_oos": curve, "btc_holdout": curve}
        out = dash.build(pf, scan, curves, acc, [{"t": 1_000_000, "equity": 10_000.0}], signals=[], now_ms=2_000_000)
        self.assertIn("<svg", out)
        self.assertIn("+20.00", out)           # unrealized (110 - 100) * 2
        self.assertIn("+9.80", out)            # realized pnl net of the opening fee
        self.assertIn("ETHUSDT", out)
        self.assertIn("Ожидание не нанесено", out)

    def test_record_replaces_recent_snapshot(self):
        import dashboard as dash
        acc = {"balance": 100.0, "positions": {}, "marks": {}}
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "h.json")
            dash.record(acc, p, now_ms=0)
            dash.record(acc, p, now_ms=60_000)
            h = dash.record(acc, p, now_ms=4 * 3_600_000)
        self.assertEqual([x["t"] for x in h], [60_000, 4 * 3_600_000])

    def test_expectation_scales_with_horizon(self):
        import dashboard as dash
        curve = [[i, 1.001 ** i * (1.01 if i % 2 else 1.0)] for i in range(100)]
        e = dash.expectation(curve)
        m7, lo7, hi7 = e["h"][7]
        m28, lo28, hi28 = e["h"][28]
        self.assertAlmostEqual(m28, 4 * m7)
        self.assertLess(lo28, lo7)
        self.assertGreater(hi28 - lo28, hi7 - lo7)


if __name__ == "__main__":
    unittest.main()
