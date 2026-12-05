import os
import unittest
from unittest import mock

from bot.broker import BitgetBroker
from check_bitget_readonly import check_connection


class BitgetReadonlyCheckTests(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(
            os.environ,
            {
                "BITGET_API_KEY": "test-key",
                "BITGET_API_SECRET": "test-secret",
                "BITGET_API_PASSPHRASE": "test-passphrase",
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_only_authenticated_get_requests_and_compatible_modes_are_checked(self):
        calls = []

        def fake_request(method, path, params=None, body=None):
            calls.append((method, path, params, body))
            if path == "/api/v2/mix/account/accounts":
                return [{"marginCoin": "USDT", "usdtEquity": "1234.56"}]
            if path == "/api/v2/mix/account/account":
                return {"marginMode": "crossed", "posMode": "one_way_mode"}
            if path == "/api/v2/mix/position/all-position":
                return []
            if path.endswith("/orders-pending") or path.endswith("/orders-plan-pending"):
                return {"entrustedList": []}
            raise AssertionError(f"Unexpected endpoint: {path}")

        output = []
        with mock.patch.object(BitgetBroker, "_request", side_effect=fake_request):
            broker = BitgetBroker(demo=False)
            result = check_connection(broker, output.append, ("BTCUSDT", "ETHUSDT"))

        self.assertEqual(result, 0)
        self.assertTrue(all(call[0] == "GET" for call in calls))
        self.assertEqual(
            [call[1] for call in calls],
            [
                "/api/v2/mix/account/accounts",
                "/api/v2/mix/account/account",
                "/api/v2/mix/account/account",
                "/api/v2/mix/position/all-position",
                "/api/v2/mix/order/orders-pending",
                "/api/v2/mix/order/orders-plan-pending",
            ],
        )
        self.assertTrue(any("balance hidden" in line for line in output))
        self.assertTrue(any("cross margin confirmed" in line for line in output))
        self.assertTrue(any("one-way position mode confirmed" in line for line in output))
        self.assertTrue(any("no open positions" in line for line in output))
        self.assertTrue(any("no pending regular" in line for line in output))
        self.assertTrue(any("no pending futures TP/SL" in line for line in output))
        self.assertNotIn("1234.56", " ".join(output))

    def test_reports_hedge_mode_but_still_checks_all_open_futures_orders(self):
        calls = []

        def fake_request(method, path, params=None, body=None):
            calls.append(path)
            if path == "/api/v2/mix/account/accounts":
                return [{"marginCoin": "USDT", "usdtEquity": "1234.56"}]
            if path == "/api/v2/mix/account/account":
                return {"marginMode": "crossed", "posMode": "hedge_mode"}
            if path == "/api/v2/mix/position/all-position":
                return []
            if path.endswith("/orders-pending"):
                return {"entrustedList": [{"symbol": "BTCUSDT", "size": "0.01"}]}
            if path.endswith("/orders-plan-pending"):
                return {"entrustedList": []}
            raise AssertionError(f"Unexpected endpoint: {path}")

        output = []
        with mock.patch.object(BitgetBroker, "_request", side_effect=fake_request):
            broker = BitgetBroker(demo=False)
            result = check_connection(broker, output.append, ("BTCUSDT",))

        self.assertEqual(result, 1)
        self.assertIn("/api/v2/mix/order/orders-pending", calls)
        self.assertIn("/api/v2/mix/order/orders-plan-pending", calls)
        rendered = " ".join(output)
        self.assertIn("hedge mode", rendered)
        self.assertIn("1 pending regular futures order", rendered)
        self.assertNotIn("0.01", rendered)

    def test_reports_all_open_positions_without_printing_details(self):
        def fake_request(method, path, params=None, body=None):
            if path == "/api/v2/mix/account/accounts":
                return [{"marginCoin": "USDT", "usdtEquity": "1234.56"}]
            if path == "/api/v2/mix/account/account":
                return {"marginMode": "crossed", "posMode": "one_way_mode"}
            if path == "/api/v2/mix/position/all-position":
                return [{
                    "symbol": "BTCUSDT", "total": "0.01", "holdSide": "long",
                    "openPriceAvg": "60000", "stopLoss": "59000",
                }]
            if path.endswith("/orders-pending") or path.endswith("/orders-plan-pending"):
                return {"entrustedList": []}
            raise AssertionError(f"Unexpected endpoint: {path}")

        output = []
        with mock.patch.object(BitgetBroker, "_request", side_effect=fake_request):
            broker = BitgetBroker(demo=False)
            result = check_connection(broker, output.append, ("BTCUSDT",))

        self.assertEqual(result, 1)
        rendered = " ".join(output)
        self.assertIn("1 open futures position", rendered)
        self.assertNotIn("60000", rendered)
        self.assertNotIn("0.01", rendered)

    def test_raw_exchange_error_is_not_printed(self):
        class BrokenBroker:
            def equity(self):
                raise RuntimeError(
                    "invalid passphrase; private detail must never appear in logs"
                )

            def account_settings(self, symbol):
                raise AssertionError("account settings should not be queried after failure")

            def open_positions(self):
                raise AssertionError("positions should not be queried after failure")

            def pending_orders(self):
                raise AssertionError("pending orders should not be queried after failure")

            def pending_trigger_orders(self):
                raise AssertionError("pending trigger orders should not be queried after failure")

        output = []
        result = check_connection(BrokenBroker(), output.append)

        self.assertEqual(result, 1)
        rendered = " ".join(output)
        self.assertIn("authentication", rendered.lower())
        self.assertNotIn("private detail", rendered)


if __name__ == "__main__":
    unittest.main()
