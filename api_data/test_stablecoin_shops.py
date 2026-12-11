import unittest
from unittest.mock import patch

import stablecoin_shops as sc


class StablecoinShopsTests(unittest.TestCase):
    def test_shops_emit_standard_offer_price_schema_alongside_legacy_fields(self):
        def fake_read(url, params=None, *, rpc=None):
            if "suggest.json" in url:
                return {"resources": {"results": {"products": [
                    {"title": "USDC Hoodie", "handle": "hoodie", "price": "65.00", "available": True},
                ]}}}
            if "cart.js" in url:
                return {"currency": "USD"}
            if "kstore.ee" in url:
                return {"data": [{
                    "name": "Mechanical Keyboard", "url": "https://kstore.ee/kb",
                    "availability": "in_stock", "price": {"amount_cents": 12900, "currency": "EUR"},
                }]}
            if "jpyc-service.com" in url:
                return {"data": {"items": [{
                    "title": "드립 커피 세트", "link": "https://shop.jp/coffee",
                    "seller_name": "Tokyo Roaster", "availability": "in_stock",
                    "jpyc_ec": {"is_demo": False, "online_purchase_available": True,
                                "price_jpyc_min": 3200, "price_jpyc_max": 3200, "requires_shipping": True},
                }]}}
            raise AssertionError(f"unexpected url: {url}")

        with patch.object(sc, "read_json", side_effect=fake_read):
            cb = sc.coinbase_shop("Hoodie")
            ks = sc.kstore("Keyboard")
            jp = sc.jpyc_ec("커피")

        self.assertEqual(cb[0]["price"], {"amount": "65.00", "currency": "USD"})
        self.assertEqual(ks[0]["price"], {"amount": "129.00", "currency": "EUR"})
        self.assertEqual(jp[0]["price"], {"amount": "3200", "currency": "JPYC"})


if __name__ == "__main__":
    unittest.main()
