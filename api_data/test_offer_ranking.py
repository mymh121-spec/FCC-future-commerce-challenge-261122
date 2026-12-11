import unittest

from offer_ranking import OfferRanker, canonical_offer_url, score_title_relevance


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


if __name__ == "__main__":
    unittest.main()
