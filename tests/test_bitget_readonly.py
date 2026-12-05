import os
import unittest
from unittest import mock

from bot.broker import BitgetBroker, Pos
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
            ],
        )
        self.assertTrue(any("balance hidden" in line for line in output))
        self.assertTrue(any("cross margin and one-way" in line for line in output))
        self.assertTrue(any("no existing positions" in line for line in output))
        self.assertTrue(any("no orders" in line for line in output))
        self.assertNotIn("1234.56", " ".join(output))

    def test_rejects_wrong_position_mode_without_trading(self):
        def fake_request(method, path, params=None, body=None):
            if path == "/api/v2/mix/account/accounts":
                return [{"marginCoin": "USDT", "usdtEquity": "1234.56"}]
            if path == "/api/v2/mix/account/account":
                return {"marginMode": "crossed", "posMode": "hedge_mode"}
            raise AssertionError(f"Unexpected endpoint: {path}")

        output = []
        with mock.patch.object(BitgetBroker, "_request", side_effect=fake_request):
            broker = BitgetBroker(demo=False)
            result = check_connection(broker, output.append, ("BTCUSDT",))

        self.assertEqual(result, 1)
        self.assertTrue(any("one-way position mode" in line for line in output))

    def test_rejects_existing_open_managed_position_without_printing_details(self):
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
            raise AssertionError(f"Unexpected endpoint: {path}")

        output = []
        with mock.patch.object(BitgetBroker, "_request", side_effect=fake_request):
            broker = BitgetBroker(demo=False)
            result = check_connection(broker, output.append, ("BTCUSDT",))

        self.assertEqual(result, 1)
        rendered = " ".join(output)
        self.assertTrue(any("existing positions" in line for line in output))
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

            def position(self, symbol):
                raise AssertionError("positions should not be queried after failure")

        output = []
        result = check_connection(BrokenBroker(), output.append)

        self.assertEqual(result, 1)
        rendered = " ".join(output)
        self.assertIn("authentication", rendered.lower())
        self.assertNotIn("private detail", rendered)


if __name__ == "__main__":
    unittest.main()
