import io
import json
import unittest
from collections import Counter
from threading import Barrier
from unittest.mock import patch

import direct_shipping as search_api


class ProductSearchTests(unittest.TestCase):
    def test_rolex_dealer_returns_available_local_offers(self):
        self.assertEqual(search_api.watch_query("롤렉스 서브마리너 시계"), "Rolex Submariner")
        product = {"title": "Submariner 126610", "vendor": "Rolex", "availableForSale": True,
                   "onlineStoreUrl": "https://grandcaliber.com/products/submariner",
                   "priceRange": {"minVariantPrice": {"amount": "12000", "currencyCode": "USD"}}}
        variants = [product, dict(product, availableForSale=False), dict(product, title="Daytona"),
                    dict(product, onlineStoreUrl="https://example.org/products/submariner")]
        data = {"data": {"search": {"nodes": variants}}, "extensions": {"context": {"country": "US"}}}
        with patch.object(search_api, "request_json", return_value=data) as request:
            result = search_api.search("US", "롤렉스 서브마리너")
        self.assertEqual(request.call_args.kwargs["json_body"]["variables"]["q"], "Rolex Submariner")
        self.assertEqual([r["title"] for r in result["items"]], [product["title"]])
        self.assertEqual(result["items"][0]["price"], {"amount": "12000", "currency": "USD"})

    def test_rolex_reference_models_have_no_price_or_stock_claim(self):
        for market, base in search_api.ROLEX_CATALOGS.items():
            with self.subTest(market=market):
                result = search_api.search(market, "롤렉스 서브마리너 126610")
                rows = result["items"] + result.get("dispatch_unverified_items", [])
                self.assertEqual([r["url"] for r in rows], [base + "/watches/submariner/m126610ln-0001"])
                self.assertIsNone(rows[0]["price"])
                self.assertNotIn("seller_availability", rows[0])

    def test_rolex_domestic_search_filters_compatible_bands(self):
        rows = [{"title": title, "market": "KR"} for title in ["롤렉스 서브마리너 호환 시계줄", "롤렉스 서브마리너"]]
        with patch.object(search_api, "danawa_products", return_value=rows) as danawa:
            result = search_api.search("KR", "Rolex Submariner")
        self.assertEqual(danawa.call_args.args[0], "롤렉스 서브마리너")
        self.assertEqual(result["items"], rows[1:])

    def test_parallel_fallback_is_shared_and_preserves_shipping_groups(self):
        shops = {"JP": {"a": "A", "b": "B"}, "CN": {"c": "C"}, "TW": {"d": "D"}}
        started = Barrier(4, timeout=4)
        calls = []

        def page(host, seller, keyword, limit, market, language="KO"):
            calls.append((seller, keyword))
            if language == "KO":
                started.wait()
                if seller == "D":
                    raise RuntimeError("unavailable")
                title = "검은 만년필" if seller == "A" else "Unrelated result"
            else:
                title = "Blue fountain pen"
            return [{"title": title, "market": market, "seller": seller, "dispatch_country": None}], {"EN"}

        with patch.object(search_api, "STOREFRONTS", shops), patch.object(search_api, "storefront_page", page), \
                patch.object(search_api, "translate_keyword", return_value="fountain pen") as translate:
            result = search_api.search("ALL", "만년필", 3)
        translate.assert_called_once_with("만년필", "EN")
        self.assertEqual(Counter(seller for seller, _ in calls), {"A": 1, "B": 2, "C": 2, "D": 1})
        self.assertEqual([item["seller"] for item in result["items"]], ["A", "B"])
        self.assertEqual([item["seller"] for item in result["dispatch_unverified_items"]], ["C"])
        self.assertEqual(set(result["errors"]), {"D"})

    def test_translation_failure_preserves_other_results(self):
        def page(host, seller, keyword, limit, market, language="KO"):
            if seller == "A":
                return [{"market": market, "title": "빨간 펜"}], {"KO"}
            return [], {"JA", "EN"}

        with patch.object(search_api, "STOREFRONTS", {"JP": {"a": "A", "b": "B"}}), \
                patch.object(search_api, "storefront_page", page), \
                patch.object(search_api, "translate_keyword", side_effect=ValueError("quota")) as translate:
            result = search_api.search("JP", "펜")
        translate.assert_called_once_with("펜", "JA")
        self.assertEqual(result["items"][0]["title"], "빨간 펜")
        self.assertIn("quota", result["errors"]["B"])

    def test_model_query_preserves_original_identifier(self):
        response = {"responseStatus": 200, "responseData": {"translatedText": "headphones"}}
        with patch.object(search_api, "request_json", return_value=response):
            self.assertEqual(search_api.translate_keyword("WH-1000XM5 헤드폰", "EN"), "headphones WH-1000XM5")

    def test_korean_model_search_uses_exact_style_and_source_price(self):
        def product(code):
            return {"productCode": code, "productType": "FOOTWEAR",
                    "copy": {"title": "테스트 신발", "subTitle": "남성 신발"},
                    "prices": {"currentPrice": 100, "currency": "KRW"},
                    "pdpUrl": {"url": "https://www.nike.com/kr/t/test/" + code}}

        variants = [product("AA1234-002"), product("AA1234-001")]
        wall = {"productGroupings": [{"products": variants}]}
        data = {"props": {"pageProps": {"initialState": {"Wall": wall}}}}
        page = '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(data) + "</script>"
        with patch.object(search_api, "urlopen", return_value=io.BytesIO(page.encode())), \
                patch.object(search_api, "storefront_page", return_value=([], {"KO"})):
            result = search_api.search("KR", "aa1234-001")
        self.assertEqual(result["errors"], {})
        self.assertEqual([item["model_code"] for item in result["items"]], ["AA1234-001"])
        self.assertEqual(result["items"][0]["price"], {"amount": "100", "currency": "KRW"})

    def test_domestic_english_search_hides_unrelated_product_on_nike_failure(self):
        rows = [{"title": "에스프레소 커피 부품"}]
        with patch.object(search_api, "storefront_page", return_value=(rows, {"KO"})), \
                patch.object(search_api, "nike_korea", side_effect=TimeoutError("timeout")) as nike, \
                patch.object(search_api, "danawa_products", return_value=[]):
            result = search_api.search("KR", "Nike Air Force 1")
        nike.assert_called_once_with("나이키 에어 포스 1", 5)
        self.assertEqual(result["items"], [])
        self.assertIn("나이키 코리아", result["errors"])

    def test_galaxy_uses_domestic_comparison_catalog_when_stores_have_no_match(self):
        link = "https://prod.danawa.com/info/?pcode=123"
        entries = [{"name": "삼성전자 갤럭시S26 256GB", "url": link},
                   {"name": "다른 휴대폰", "url": link}]
        page = '<script type="application/ld+json">' + json.dumps(
            {"@type": "ItemList", "itemListElement": entries}) + "</script>"
        with patch.object(search_api, "samsung_products", return_value=[]), \
                patch.object(search_api, "storefront_page", return_value=([], {"KO"})), \
                patch.object(search_api, "urlopen", return_value=io.BytesIO(page.encode())):
            result = search_api.search("KR", "갤럭시 s26")
        self.assertEqual(result["errors"], {})
        self.assertEqual([item["title"] for item in result["items"]], [entries[0]["name"]])
        self.assertEqual(result["items"][0]["url"], link)

    def test_ebay_missing_credentials_offers_translated_marketplace_link(self):
        with patch.object(search_api, "credential", side_effect=ValueError("missing")), \
                patch.object(search_api, "translate_keyword", return_value="Galaxy S26"):
            result = search_api.search("GB", "갤럭시 s26", postal_code="04320")
        self.assertIn("eBay", result["errors"])
        self.assertEqual(result["items"], [])
        self.assertEqual(result["browser_search"]["ebay"], "https://www.ebay.co.uk/sch/i.html?_nkw=Galaxy+S26")

    def test_ebay_translation_failure_keeps_original_query(self):
        with patch.object(search_api, "ebay", return_value=[]), \
                patch.object(search_api, "translate_keyword", side_effect=TimeoutError("timeout")):
            result = search_api.search("US", "갤럭시 s26", postal_code="04320")
        self.assertIn("eBay 재검색", result["errors"])
        self.assertIn(search_api.urlencode({"_nkw": "갤럭시 s26"}), result["browser_search"]["ebay"])

    def test_japan_s26_search_uses_japanese_offer_and_keeps_shipping_unverified(self):
        path = "/jp/smartphones/galaxy-s26/buy/"
        url = "https://www.samsung.com" + path + "?SM-TEST"
        listing = {"price": "120000", "priceCurrency": "JPY", "url": url,
                   "availability": "https://schema.org/InStock"}
        product = {"name": "Galaxy S26 256 GB｜12 GB Black", "sku": "SM-TEST", "offers": listing}
        schema = [{"hasVariant": [{"name": "Galaxy S26 carrier option"}, product]}]
        pages = ['<script type="application/ld+json">' + json.dumps(schema) + '</script>', ""]
        with patch.object(search_api, "urlopen", side_effect=[io.BytesIO(s.encode()) for s in pages]), \
                patch.object(search_api, "storefront_page", return_value=([], {"KO"})):
            result = search_api.search("JP", "s26")
        self.assertEqual(result["errors"], {})
        item, = result["items"]
        self.assertEqual((item["url"], item["price"]), (url, {"amount": "120000", "currency": "JPY"}))
        self.assertEqual(item["kr_direct_shipping"], "unverified")

    def test_samsung_us_reads_standalone_product_with_decimal_price(self):
        url = "https://www.samsung.com/us/smartphones/galaxy-s26/buy/unlocked/"
        product = {"@type": "Product", "name": "Galaxy S26 256GB", "sku": "SM-TEST",
                   "offers": {"priceCurrency": "USD", "price": "750.99", "url": url,
                              "availability": "https://schema.org/InStock"}}
        page = '<script type="application/ld+json">' + json.dumps(product) + '</script>'
        with patch.object(search_api, "samsung_page", side_effect=[page, TimeoutError("timeout")]):
            item, = search_api.samsung_products("US", "갤럭시 s26", "s26", 5)
        self.assertEqual((item["url"], item["price"]), (url, {"amount": "750.99", "currency": "USD"}))

    def test_expanding_abroad_only_calls_overseas_stores(self):
        shops = {"KR": {"local": "국내"}, "CN": {"abroad": "해외"}}
        rows = [{"market": "CN", "title": "신발", "dispatch_country": None}]
        with patch.object(search_api, "STOREFRONTS", shops), \
                patch.object(search_api, "storefront_page", return_value=(rows, {"KO"})) as page, \
                patch.object(search_api, "nike_korea") as nike:
            result = search_api.search("OVERSEAS", "신발")
        page.assert_called_once_with("abroad", "해외", "신발", 5, "CN")
        nike.assert_not_called()
        self.assertEqual(result["dispatch_unverified_items"], rows)

    def test_model_only_query_skips_translation(self):
        with patch.object(search_api, "storefront_page", return_value=([], {"EN"})), \
                patch.object(search_api, "translate_keyword") as translate:
            result = search_api.search("JP", "WH-1000XM5")
        translate.assert_not_called()
        self.assertEqual(result["translated_queries"], {})

    def test_market_router_supports_custom_provider_extension(self):
        class CustomProvider:
            def supports(self, query):
                return query.market == "CUSTOM"

            def search(self, query):
                return {"market": query.market, "items": [{"title": query.keyword}], "errors": {}}

        router = search_api.MarketRouter(providers=(CustomProvider(), search_api.StorefrontMarketProvider()))
        result = router.search(search_api.SearchQuery("CUSTOM", "테스트 상품"))
        self.assertEqual(result["items"], [{"title": "테스트 상품"}])

    def test_universal_open_market_providers_handle_arbitrary_items_and_degrade_gracefully(self):
        rakuten_item = search_api.offer("Keychron K8 무선 기계식 키보드", "https://item.rakuten.co.jp/shop/k8",
                                        search_api.money(12800, "JPY"), None, "destination_filter")
        with patch.object(search_api, "rakuten", return_value=[rakuten_item]):
            res_rk = search_api.search("RAKUTEN", "기계식 키보드")
        self.assertEqual(len(res_rk["items"]), 1)
        self.assertEqual(res_rk["items"][0]["seller"], "Rakuten")
        self.assertIn("rakuten", res_rk["browser_search"])

        ali_payload = {
            "market": "CN",
            "destination_country": "KR",
            "items": [search_api.offer("스테인리스 보온 텀블러 500ml", "https://aliexpress.com/item/1",
                                       search_api.money(15000, "KRW"), search_api.money(0, "KRW"),
                                       "freight_quote", "CN")],
            "dispatch_unverified_items": [],
            "shipping_errors": {},
        }
        with patch.object(search_api, "aliexpress_search", return_value=ali_payload):
            res_ae = search_api.search("ALIEXPRESS", "텀블러 500ml")
        self.assertEqual(res_ae["items"][0]["seller"], "AliExpress")
        self.assertIn("aliexpress", res_ae["browser_search"])

        naver_payload = {
            "source": "NAVER 웹문서 검색",
            "results": [{"title": "<b>캠핑 의자</b> 경량 접이식", "link": "https://smartstore.naver.com/shop/products/1"}],
        }
        with patch.object(search_api, "naver_web_search", return_value=naver_payload):
            res_nv = search_api.search("NAVER", "캠핑 의자")
        self.assertEqual(res_nv["items"][0]["title"], "캠핑 의자 경량 접이식")
        self.assertEqual(res_nv["items"][0]["seller"], "smartstore.naver.com")

        # Missing credentials degrade gracefully into errors + browser_search link
        with patch.object(search_api, "credential", side_effect=ValueError("missing key")):
            degraded = search_api.search("RAKUTEN", "노이즈 캔슬링 헤드폰")
        self.assertEqual(degraded["items"], [])
        self.assertIn("Rakuten", degraded["errors"])
        self.assertIn("rakuten", degraded["browser_search"])

    def test_danawa_extracts_price_and_translation_uses_cache_and_cli_markets_synced(self):
        for expected_market in ("RAKUTEN", "ALIEXPRESS", "NAVER", "US", "KR", "ALL", "OVERSEAS"):
            self.assertIn(expected_market, search_api.CLI_MARKETS)

        link = "https://prod.danawa.com/info/?pcode=999"
        entries = [{
            "name": "로지텍 무선 마우스 G304",
            "url": link,
            "offers": {"lowPrice": "39,900", "priceCurrency": "KRW"},
        }]
        page = '<script type="application/ld+json">' + json.dumps(
            {"@type": "ItemList", "itemListElement": entries}
        ) + "</script>"
        with patch.object(search_api, "urlopen", return_value=io.BytesIO(page.encode())):
            rows = search_api.danawa_products("로지텍 무선 마우스", 5)
        self.assertEqual(rows[0]["price"], {"amount": "39900", "currency": "KRW"})

        reply = {"responseStatus": 200, "responseData": {"translatedText": "wireless mouse"}}
        with patch.object(search_api, "request_json", return_value=reply) as req:
            first = search_api.translate_keyword("무선 마우스 캐시테스트", "EN")
            second = search_api.translate_keyword("무선 마우스 캐시테스트", "EN")
        self.assertEqual(first, "wireless mouse")
        self.assertEqual(second, "wireless mouse")
        req.assert_called_once()


if __name__ == "__main__":
    unittest.main()
