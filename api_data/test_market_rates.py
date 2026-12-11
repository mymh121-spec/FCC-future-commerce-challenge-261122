import unittest
from decimal import Decimal
from unittest.mock import patch

import market_rates


class MarketRatesTests(unittest.TestCase):
    def test_fiat_rates_supports_extended_currencies_and_jpy_unit_scaling(self):
        def fake_fetch(url):
            code = url.rsplit("/", 1)[-1]
            values = {
                "0000001": Decimal("1400.50"),   # USD (1)
                "0000002": Decimal("920.00"),    # JPY (100 -> 9.20)
                "0000012": Decimal("1780.00"),   # GBP (1)
                "0000017": Decimal("910.00"),    # AUD (1)
            }
            if code in values:
                row = {"TIME": "20261204", "ITEM_CODE1": code, "DATA_VALUE": values[code]}
                return {"StatisticSearch": {"row": [row]}}
            return {"RESULT": {"CODE": "INFO-200"}}

        with patch.object(market_rates, "fetch", side_effect=fake_fetch):
            rates = market_rates.fiat_rates()
        self.assertEqual(rates["USD"]["krw_per_unit"], "1400.50")
        self.assertEqual(rates["JPY"]["krw_per_unit"], "9.20")
        self.assertEqual(rates["GBP"]["krw_per_unit"], "1780.00")
        self.assertEqual(rates["AUD"]["krw_per_unit"], "910.00")
        self.assertIsNone(rates["TWD"]["krw_per_unit"])

    def test_convert_to_krw_handles_fiat_cny_alias_and_stablecoins(self):
        payload = {
            "fiat": {
                "USD": {"krw_per_unit": "1400"},
                "JPY": {"krw_per_unit": "9.5"},
                "CNH": {"krw_per_unit": "195"},
            },
            "stablecoins": {
                "USDC": {"krw_per_unit": "1402"},
            },
        }
        self.assertEqual(market_rates.convert_to_krw({"amount": "100", "currency": "USD"}, payload), "140000")
        self.assertEqual(market_rates.convert_to_krw({"amount": "1000", "currency": "JPY"}, payload), "9500")
        self.assertEqual(market_rates.convert_to_krw({"amount": "10", "currency": "CNY"}, payload), "1950")
        self.assertEqual(market_rates.convert_to_krw({"amount": "50", "currency": "USDC"}, payload), "70100")
        self.assertEqual(market_rates.convert_to_krw({"amount": "25000", "currency": "KRW"}, payload), "25000")


if __name__ == "__main__":
    unittest.main()
