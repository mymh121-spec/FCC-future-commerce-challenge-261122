"""같은 검색 결과를 대시보드, 구매 흐름, 구매 에이전트에서 비교한다."""

import pytest
from streamlit.testing.v1 import AppTest

from fcc_commerce.agent_orchestrator import MainCommerceAgent
from fcc_commerce.bridge import offer_dict_to_canonical
from fcc_commerce.buyer_bridge import create_order_from_search_offer
from fcc_commerce.purchase_flow import UnifiedPurchaseFlowService
from fcc_commerce.repository import CommerceDatabase


@pytest.fixture
def offers():
    return [
        {
            "title": f"WH-1000XM5 {kind}",
            "seller": seller,
            "url": f"https://shop.example/{seller}",
            "market": "KR",
            "dispatch_country": "KR",
            "price": {"currency": "KRW", "amount": str(price)},
            "shipping": {"currency": "KRW", "amount": 0},
        }
        for seller, kind, price in (("A", "헤드폰", 450000), ("C", "케이스", 10000), ("B", "헤드폰", 350000))
    ]


def test_flow_ranks_before_limiting_and_respects_requested_kind(offers):
    with CommerceDatabase(":memory:") as db:
        service = UnifiedPurchaseFlowService(db)
        result = service.search_offers("WH-1000XM5", extra_offers=offers, limit=2)
        assert [o.known_subtotal_krw for o in result.offers] == [350000, 450000]
        cases = service.search_offers("WH-1000XM5 케이스", extra_offers=offers, limit=1)
        assert cases.offers[0].seller == "C"


def test_agent_keeps_accessories_out_of_headphone_tradeoffs(offers, monkeypatch):
    monkeypatch.delenv("FCC_ENABLE_LLM_PARSER", raising=False)
    agent = MainCommerceAgent(search_fn=lambda *_: {"items": offers})
    comparison = agent.plan_and_compare("WH-1000XM5").comparison
    assert [c.seller for c in comparison.eligible] == ["B", "A", "C"]
    assert [t.price_diff_krw for t in comparison.tradeoffs] == [100000]
    assert agent.plan_and_compare("WH-1000XM5 케이스").comparison.eligible[0].seller == "C"


@pytest.mark.parametrize("price", [
    None,
    {"currency": "KRW", "amount": "0"},
    {"currency": "KRW", "amount": "NaN"},
    {"currency": "KRW", "amount": "미정"},
    {"currency": "USD", "amount": "200"},
])
def test_shipping_alone_is_not_a_product_price(offers, price):
    item = {**offers[0], "price": price, "shipping": {"currency": "KRW", "amount": "3000"}}
    rates = {"fiat": {"USD": {"krw_per_unit": None}}}
    assert offer_dict_to_canonical(item, rates_payload=rates).total_to_door_krw is None
    with CommerceDatabase(":memory:") as db:
        service = UnifiedPurchaseFlowService(db, rates=rates)
        result = service.search_offers("WH-1000XM5", extra_offers=[item, offers[2]])
        assert [o.known_subtotal_krw for o in result.offers] == [350000, None]
        with pytest.raises(ValueError, match="가격"):
            service.build_quote(buyer_id="test", offer=item)
        with pytest.raises(ValueError, match="원화"):
            create_order_from_search_offer(buyer_id="test", item=item, engine=service.engine, rates=rates)


def _show_results(items):
    from unittest.mock import patch

    import search_app

    with patch.object(search_app, "cached_market_rates", return_value={}):
        search_app.show_results({"market": "KR", "items": items}, None, {}, "WH-1000XM5", "가격 우선")


def test_search_screen_prices_clusters_and_order_choices(offers):
    unknown = {**offers[0], "seller": "D", "url": "https://shop.example/D",
               "price": {"currency": "USD", "amount": "100"}}
    screen = AppTest.from_function(_show_results, args=([*offers, unknown],), default_timeout=30).run()
    assert not screen.exception
    assert list(screen.dataframe[0].value["판매처"]) == ["B", "A", "D", "C"]
    assert list(screen.dataframe[1].value["최저 비교가(원)"]) == [350000, 10000]
    assert [label.split(" | ")[0] for label in screen.selectbox[0].options] == ["B", "A", "C"]
