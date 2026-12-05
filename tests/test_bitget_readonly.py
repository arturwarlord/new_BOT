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

    def test_only_authenticated_get_requests_are_made(self):
        calls = []

        def fake_request(method, path, params=None, body=None):
            calls.append((method, path, params, body))
            if path == "/api/v2/mix/account/accounts":
                return [{"marginCoin": "USDT", "usdtEquity": "1234.56"}]
            if path == "/api/v2/mix/position/all-position":
                return []
            raise AssertionError(f"Unexpected endpoint: {path}")

        output = []
        with mock.patch.object(BitgetBroker, "_request", side_effect=fake_request):
            broker = BitgetBroker(demo=False)
            result = check_connection(broker, output.append)

        self.assertEqual(result, 0)
        self.assertEqual([call[0] for call in calls], ["GET", "GET"])
        self.assertEqual(
            [call[1] for call in calls],
            [
                "/api/v2/mix/account/accounts",
                "/api/v2/mix/position/all-position",
            ],
        )
        self.assertTrue(any("balance hidden" in line for line in output))
        self.assertTrue(any("details hidden" in line for line in output))
        self.assertTrue(any("no orders were sent" in line for line in output))
        self.assertNotIn("1234.56", " ".join(output))

    def test_raw_exchange_error_is_not_printed(self):
        class BrokenBroker:
            def equity(self):
                raise RuntimeError(
                    "invalid passphrase; private detail must never appear in logs"
                )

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
