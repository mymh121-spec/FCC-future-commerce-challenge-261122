import unittest
from itertools import permutations

from offer_ranking import OfferRanker, canonical_offer_url, score_title_relevance


def offer(seller, amount, title="WH-1000XM5 헤드폰", *, shipping=None, currency="KRW"):
    return {
        "seller": seller,
        "title": title,
        "url": f"https://shop.example/{seller}",
        "price": {"amount": amount, "currency": currency} if amount is not None else None,
        "shipping": {"amount": shipping, "currency": currency} if shipping is not None else None,
    }


class OfferRankingTests(unittest.TestCase):
    def test_main_product_scores_higher_than_accessory_noise(self):
        main_score = score_title_relevance("소니 WH-1000XM5 무선 노이즈 캔슬링 헤드폰", "WH-1000XM5 헤드폰", True)
        case_score = score_title_relevance("소니 WH-1000XM5 헤드폰 호환 실리콘 케이스 커버", "WH-1000XM5 헤드폰", True)
        wrong_model = score_title_relevance("소니 WH-1000XM4 무선 헤드폰", "WH-1000XM5 헤드폰", True)
        self.assertGreater(main_score, case_score)
        self.assertGreater(main_score, wrong_model)

        # When the user explicitly searches for a case, it is not penalized
        explicit_case = score_title_relevance("소니 WH-1000XM5 헤드폰 케이스", "WH-1000XM5 케이스", True)
        self.assertGreater(explicit_case, case_score)

    def test_korean_compound_spacing_and_deduplication(self):
        ranker = OfferRanker()
        items = [
            {"title": "Keychron K8 무선기계식키보드 적축", "url": "https://shop.example/k8?utm_source=ads",
             "seller": "ShopA", "price": {"amount": "120000", "currency": "KRW"}},
            {"title": "Keychron K8 무선기계식키보드 적축", "url": "https://shop.example/k8?fbclid=123",
             "seller": "ShopA", "price": {"amount": "120000", "currency": "KRW"}},
            {"title": "키크론 K8 호환 보호필름 파우치", "url": "https://shop.example/pouch",
             "seller": "ShopB", "price": {"amount": "9000", "currency": "KRW"}},
        ]
        self.assertEqual(
            canonical_offer_url("https://shop.example/k8/?utm_source=ads&id=1"),
            "https://shop.example/k8?id=1",
        )
        ranked = ranker.rank(items, "무선 기계식 키보드 K8")
        self.assertEqual(len(ranked), 2)
        self.assertIn("무선기계식키보드", ranked[0]["title"])

    def test_price_priority_converts_to_krw_and_prefers_cheaper_comparable_offers(self):
        rates = {
            "fiat": {"USD": {"krw_per_unit": "1400"}, "JPY": {"krw_per_unit": "9.5"}},
            "stablecoins": {},
        }
        title = "소니 WH-1000XM5 무선 헤드폰"
        items = [
            {"title": title, "url": "https://a.example/xm5", "seller": "A",
             "price": {"amount": "300", "currency": "USD"}, "shipping": {"amount": "20", "currency": "USD"}},
            {"title": title, "url": "https://b.example/xm5", "seller": "B",
             "price": {"amount": "42000", "currency": "JPY"}, "shipping": None},
            {"title": title, "url": "https://c.example/xm5", "seller": "C",
             "price": {"amount": "389000", "currency": "KRW"}, "shipping": None},
            {"title": title, "url": "https://d.example/xm5", "seller": "D", "price": None, "shipping": None},
        ]
        ranker = OfferRanker()
        by_relevance = ranker.rank(items, "WH-1000XM5 헤드폰", rates=rates)
        by_price = ranker.rank(items, "WH-1000XM5 헤드폰", rates=rates, price_priority=True)

        self.assertEqual([item["seller"] for item in by_price], ["C", "B", "A", "D"])
        self.assertEqual(by_price[0]["total_krw"], "389000")
        self.assertEqual(by_price[1]["total_krw"], "399000")
        self.assertFalse(by_price[1]["total_includes_shipping"])
        self.assertEqual(by_price[2]["total_krw"], "448000")
        self.assertTrue(by_price[2]["total_includes_shipping"])
        self.assertIsNone(by_price[3]["total_krw"])
        self.assertEqual(len(by_relevance), 4)

    def test_price_priority_does_not_promote_cheap_accessories(self):
        rates = {"fiat": {"USD": {"krw_per_unit": "1400"}}, "stablecoins": {}}
        items = [
            {"title": "소니 WH-1000XM5 헤드폰 호환 케이스 커버", "url": "https://x.example/case", "seller": "X",
             "price": {"amount": "5", "currency": "USD"}, "shipping": None},
            {"title": "소니 WH-1000XM5 무선 헤드폰", "url": "https://y.example/hp", "seller": "Y",
             "price": {"amount": "300", "currency": "USD"}, "shipping": None},
        ]
        ranked = OfferRanker().rank(items, "WH-1000XM5 헤드폰", rates=rates, price_priority=True)
        self.assertEqual(ranked[0]["seller"], "Y")

    def test_accessory_cannot_change_main_product_order_in_any_input_order(self):
        items = [offer("A", 450000), offer("B", 350000), offer("C", 10000, "WH-1000XM5 케이스")]
        for sample in permutations(items):
            with self.subTest(sellers=[i["seller"] for i in sample]):
                ranked = OfferRanker().rank(iter(sample), "WH-1000XM5", price_priority=True)
                self.assertEqual([i["seller"] for i in ranked], ["B", "A", "C"])
        self.assertNotIn("total_krw", items[0])

    def test_price_comes_before_title_word_order_but_not_before_model_or_product_type(self):
        items = [
            offer("exact", 450000),
            offer("cheaper", 449999, "소니 WH1000XM5 무선 헤드폰"),
            offer("other", 20000, "WH-1000XM4 헤드폰"),
            offer("case", 10000, "WH-1000XM5 헤드폰 케이스"),
            offer("accessory", 5000, "WH-1000XM5 액세서리"),
        ]
        ranker = OfferRanker()
        self.assertEqual(ranker.rank(items, "WH-1000XM5 헤드폰")[0]["seller"], "exact")
        ranked = ranker.rank(items, "WH-1000XM5 헤드폰", price_priority=True, limit=2)
        self.assertEqual([i["seller"] for i in ranked], ["cheaper", "exact"])

    def test_requested_accessory_including_compatible_and_english_variants(self):
        items = [
            offer("case", 10000, "WH-1000XM5 케이스"),
            offer("compatible", 8000, "WH-1000XM5 호환 실리콘 케이스"),
            offer("english", 9000, "WH-1000XM5 Protective Case"),
            offer("strap", 4000, "WH-1000XM5 스트랩"),
            offer("main", 3000),
        ]
        ranked = OfferRanker().rank(items, "WH-1000XM5 케이스", price_priority=True, limit=3)
        self.assertEqual([i["seller"] for i in ranked], ["compatible", "english", "case"])

    def test_free_shipping_and_unknown_or_invalid_prices(self):
        items = [
            offer("unknown", None),
            offer("no-rate", "50", currency="USD"),
            offer("zero", "0", shipping=10),
            offer("bad", "NaN"),
            offer("free-shipping", 900000, shipping=0),
            offer("shipping", 890000, shipping=11000),
            offer("no-shipping-info", 899999),
        ]
        ranked = OfferRanker().rank(items, "WH-1000XM5", price_priority=True)
        self.assertEqual([i["total_krw"] for i in ranked[:3]], ["899999", "900000", "901000"])
        self.assertFalse(ranked[0]["total_includes_shipping"])
        self.assertTrue(ranked[1]["total_includes_shipping"])
        self.assertTrue(all(i["total_krw"] is None for i in ranked[3:]))

    def test_cheaper_duplicate_survives_before_limit_and_feedback_is_preserved(self):
        items = [
            offer("A", 450000),
            offer("B", 400000),
            {**offer("A", 350000), "url": "https://shop.example/A?utm_source=ads"},
            offer("C", 150000),
            offer("D", 800000),
        ]
        ranked = OfferRanker().rank(
            items, "WH-1000XM5", price_priority=True, limit=3,
            ratings={"D": "찾던 상품", "C": "다른 상품"}, product_key_fn=lambda item: item["seller"],
        )
        self.assertEqual([i["total_krw"] for i in ranked], ["800000", "350000", "400000"])

    def test_equal_prices_use_relevance_then_stable_input_order(self):
        items = [offer("A", 350000, "WH-1000XM5 무선 헤드폰"), offer("B", 350000), offer("C", 350000)]
        ranked = OfferRanker().rank(items, "WH-1000XM5 헤드폰", price_priority=True)
        self.assertEqual([i["seller"] for i in ranked], ["B", "C", "A"])

    def test_unknown_sellers_and_accessories_included_with_main_product(self):
        items = [
            offer("expensive", 450000),
            offer("cheap", 350000),
            offer("bundle", 340000, "WH-1000XM5 헤드폰 케이스 포함"),
            offer("case", 5000, "WH-1000XM5 case"),
        ]
        for item in items:
            del item["seller"]
        ranked = OfferRanker().rank(items, "WH1000XM5", price_priority=True)
        self.assertEqual([i["total_krw"] for i in ranked], ["340000", "350000", "450000", "5000"])

    def test_model_number_boundary_and_explicit_storage(self):
        items = [offer("other", 10, "S260 256GB"), offer("size", 20, "S26 128GB"),
                 offer("match", 500000, "Galaxy S26 256GB")]
        ranked = OfferRanker().rank(items, "갤럭시 S26 256GB", price_priority=True)
        self.assertEqual(ranked[0]["seller"], "match")


if __name__ == "__main__":
    unittest.main()
