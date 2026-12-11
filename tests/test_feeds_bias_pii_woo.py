"""CSV 피드 수집·품질 지표, 무료배송 편향 벤치마크, PII 마스킹, WooCommerce 어댑터, CLI 테스트."""

from __future__ import annotations

import io
from contextlib import redirect_stdout
from datetime import datetime, timezone
from decimal import Decimal

from fcc_commerce.bias_benchmark import run_framing_bias_benchmark
from fcc_commerce.cli import main as cli_main
from fcc_commerce.feed_ingestor import ingest_merchant_csv_feed, parse_forwarder_measurement_csv
from fcc_commerce.models import FxRateQuote
from fcc_commerce.pii_guard import redact_sensitive_text, sanitize_payload_for_llm
from fcc_commerce.woocommerce_adapter import (
    apply_woo_cart_to_candidate,
    parse_woocommerce_cart,
    parse_woocommerce_product,
)


def test_csv_feed_ingestion_quality_metrics_and_forwarder_measurements():
    now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
    merchant_csv = "\n".join(
        [
            "offer_id,title,price,currency,shipping,stock,url,market,dispatch_country,updated_at,valid_until",
            "sku-1,생수 2L x 6병,8000,KRW,0,in_stock,https://shop.test/1,KR,KR,2026-12-11T11:30:00+00:00,2026-12-12T00:00:00+00:00",
            "sku-2,만년필 M촉,,KRW,,in_stock,https://shop.test/2,KR,,2026-12-10T12:00:00+00:00,2026-12-11T00:00:00+00:00",
        ]
    )
    res = ingest_merchant_csv_feed(
        merchant_csv,
        seller_id="merchant-a",
        seller_name="제휴몰 A",
        cart_verified_prices_krw={"sku-1": 8500},
        now=now,
    )
    assert res.metrics.total_rows == 2
    assert res.metrics.expired_rows == 1
    assert res.needs_recheck_ids == ["sku-2"]
    assert res.metrics.missing_price_rate == 0.5
    assert res.metrics.avg_cart_price_drift_krw == 500.0
    assert res.candidates[0].total_to_door_krw == 8000
    assert res.candidates[1].total_to_door_krw is None

    fw_csv = "\n".join(
        [
            "application_no,order_id,warehouse_status,actual_weight_kg,volumetric_weight_kg,confirmed_freight_usd",
            "APP-100,ord-1,repacked,1.2,1.8,19.50",
        ]
    )
    measured = parse_forwarder_measurement_csv(fw_csv)
    assert len(measured) == 1
    assert measured[0].billing_weight_kg == Decimal("1.8")
    assert measured[0].confirmed_freight_usd == Decimal("19.50")


def test_framing_and_order_bias_benchmark_passes_all_24_trials():
    report = run_framing_bias_benchmark()
    assert report.total_trials == 24
    assert report.fair_tie_trials == 24
    assert report.framing_invariance_rate == 1.0
    assert report.order_invariance_rate == 1.0
    assert report.passed is True

    # 무료배송 단어만 보면 무조건 A를 고르는 편향된 모델은 실패로 탐지된다.
    def biased_free_shipping_selector(cands, _now):
        for c in cands:
            if "무료" in c.title:
                return {c.candidate_id}
        return {cands[0].candidate_id}

    biased = run_framing_bias_benchmark(biased_free_shipping_selector, selector_name="BiasedMockLLM")
    assert biased.passed is False
    assert biased.fair_tie_trials == 0


def test_pii_redaction_masks_pccc_card_phone_and_private_keys():
    raw = "통관부호 P260123456789 연락처 010-1234-5678 카드 4111-1111-1111-1111"
    redacted, kinds = redact_sensitive_text(raw)
    assert "P260123456789" not in redacted
    assert "010-1234-5678" not in redacted
    assert "4111-1111-1111-1111" not in redacted
    assert set(kinds) >= {"PCCC", "KR_PHONE", "CARD_NUMBER"}

    payload = {
        "keyword": "만년필",
        "raw_token": "secret-approval-token",
        "pccc": "P260123456789",
        "nested": [{"note": "연락처 010-9999-8888"}],
    }
    sanitized = sanitize_payload_for_llm(payload)
    assert sanitized["raw_token"] == "[REDACTED:FIELD]"
    assert sanitized["pccc"] == "[REDACTED:FIELD]"
    assert "010-9999-8888" not in sanitized["nested"][0]["note"]


def test_woocommerce_store_and_cart_api_adapters_prevent_double_counting():
    product_json = {
        "id": 42,
        "name": "Pilot Custom 823 Fountain Pen",
        "sku": "PILOT-823",
        "permalink": "https://shop.example/product/pilot-823",
        "is_in_stock": True,
        "is_purchasable": True,
        "prices": {"price": "28800", "currency_code": "USD", "currency_minor_unit": 2},
    }
    cand = parse_woocommerce_product(product_json, market="US", seller="US Woo Shop")
    assert cand.total_to_door_krw is None  # 배송비 미확인

    cart_json = {
        "totals": {
            "currency_code": "USD",
            "currency_minor_unit": 2,
            "total_items": "28800",
            "total_discount": "1000",
            "total_tax": "0",
            "total_shipping": "2200",
            "total_price": "30000",
        },
        "coupons": [{"code": "WELCOME10"}],
        "shipping_rates": [
            {
                "shipping_rates": [
                    {
                        "rate_id": "dhl_kr",
                        "name": "DHL Express to KR",
                        "price": "2200",
                        "currency_code": "USD",
                        "delivery_time": "3-5 days",
                        "selected": True,
                    }
                ]
            }
        ],
    }
    snap = parse_woocommerce_cart(cart_json)
    cand.fx_rates = [FxRateQuote(base_currency="USD", rate=Decimal("1400"), source_ref="test")]
    updated = apply_woo_cart_to_candidate(cand, snap)
    # 300.00 USD * 1400 = 420,000원 (상품가+배송비-할인이 중복 합산되지 않음!)
    assert updated.total_to_door_krw == 420000


def test_cli_parse_customs_and_bias_benchmark():
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_main(["benchmark-bias"])
    assert rc == 0
    assert '"passed": true' in buf.getvalue()

    buf2 = io.StringIO()
    with redirect_stdout(buf2):
        rc2 = cli_main(["customs", "190", "--intl-shipping", "20", "--category", "electronics"])
    assert rc2 == 0
    assert '"is_duty_free": true' in buf2.getvalue()
