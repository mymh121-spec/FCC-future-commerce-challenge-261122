import unittest

from offer_pricing import krw_from_amount, price_priority_score


class OfferPricingTests(unittest.TestCase):
    def test_krw_from_amount_rounds_half_even_and_rejects_bad_input(self):
        self.assertEqual(krw_from_amount("100", "1400"), "140000")
        self.assertEqual(krw_from_amount("1000", "9.2"), "9200")
        self.assertEqual(krw_from_amount("0.5", "1"), "0")
        self.assertEqual(krw_from_amount("1.5", "1"), "2")
        self.assertEqual(krw_from_amount("2.5", "1"), "2")
        self.assertEqual(krw_from_amount("12.99", "1401.55"), "18206")
        for bad in ("", "abc", "-5", "1e3", "1,000", " 5"):
            self.assertEqual(krw_from_amount(bad, "10"), "")
            self.assertEqual(krw_from_amount("10", bad), "")

    def test_price_priority_score_penalizes_expensive_and_unknown_prices(self):
        self.assertEqual(price_priority_score(50.0, "10000", "10000"), 50.0)
        self.assertAlmostEqual(price_priority_score(50.0, "11000", "10000"), 47.0)
        self.assertEqual(price_priority_score(50.0, "90000", "10000"), 20.0)
        self.assertEqual(price_priority_score(50.0, "", "10000"), 35.0)
        self.assertEqual(price_priority_score(50.0, "100", "0"), 35.0)


if __name__ == "__main__":
    unittest.main()
