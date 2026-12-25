"""검색 → 견적/결제최적화 → 주문 → 승인 → 가상결제(장애/3DS/지연/재승인) → 환불·정산 통합 E2E 테스트."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from fcc_commerce.api_client import FccApiClient  # noqa: E402
from fcc_commerce.api_server import create_app  # noqa: E402
from fcc_commerce.cli import main as cli_main  # noqa: E402
from fcc_commerce.models import PointPolicy  # noqa: E402
from fcc_commerce.purchase_flow import UnifiedPurchaseFlowService  # noqa: E402
from fcc_commerce.repository import CommerceDatabase  # noqa: E402


def test_unified_e2e_happy_path_search_quote_approve_pay_partial_and_full_refund():
    """검색 → 제주 도서산간+쿠폰 견적 → 주문 → 승인 → 가상 결제 → 부분 환불 → 잔여 전액 환불 → 정산 0원 정합성."""
    with CommerceDatabase(":memory:") as db:
        svc = UnifiedPurchaseFlowService(db)
        buyer = "buyer-e2e-1"

        # 1) 자연어 검색
        search_res = svc.search_offers("생수 두 묶음을 2만 원 안에서 포인트 아끼고 사줘")
        assert search_res.source_mode == "mock_catalog"
        assert len(search_res.offers) >= 2
        offer = search_res.offers[0].raw_offer

        # 2) 제주(63000) 도서산간 + 쿠폰 + 포인트 보존 견적
        quote = svc.build_quote(
            buyer_id=buyer,
            offer=offer,
            quantity=1,
            postal_code="63000",
            common_coupon_krw=1000,
            extra_coupon_krw=2000,
            approved_points=3000,
            actual_points=3000,
            budget_krw=20000,
            point_policy=PointPolicy.PRESERVE,
        )
        assert quote.remote_surcharge_krw == 3000
        assert quote.final_points_used_krw == 0  # 포인트 보존 정책으로 추가 쿠폰 선택
        assert quote.final_cash_krw == quote.item_subtotal_krw + quote.base_shipping_krw + 3000 - 3000

        # 3) 주문 생성 (PENDING_APPROVAL) — 승인과 분리
        order_detail = svc.create_order_from_quote(buyer_id=buyer, quote=quote)
        assert order_detail.status == "PENDING_APPROVAL"
        assert "issue_approval" in order_detail.available_actions
        assert "cancel" in order_detail.available_actions

        # 4) 일회성 승인 발급
        apr = svc.issue_approval(buyer_id=buyer, order_id=order_detail.order_id)
        ready_detail = svc.engine.get_order_detail(buyer, order_detail.order_id)
        assert ready_detail.status == "APPROVED_READY"
        assert "execute_payment" in ready_detail.available_actions

        # 5) 가상 결제 실행
        pay = svc.execute_mock_payment(
            buyer_id=buyer,
            order_id=order_detail.order_id,
            raw_token=apr.raw_token,
            pg_behavior="approve",
        )
        assert pay.outcome.status == "CONFIRMED"
        assert pay.order_detail.remaining_refundable_minor == quote.final_cash_krw
        assert len(pay.pg_debug_trace) >= 1
        assert pay.pg_debug_trace[-1]["action"] == "charge"

        # 6) 부분 환불 (5,000원)
        rf1 = svc.refund_order(
            buyer_id=buyer,
            order_id=order_detail.order_id,
            amount_minor=5000,
            reason="1차 부분 환불",
            idempotency_key="rf-key-1",
        )
        assert rf1.status == "COMPLETED"
        assert rf1.is_partial is True
        assert rf1.order_detail.status == "PARTIALLY_REFUNDED"
        assert rf1.order_detail.remaining_refundable_minor == quote.final_cash_krw - 5000

        # 동일 멱등성 키 재요청은 추가 환불 없이 기존 레코드를 반환한다.
        rf1_dup = svc.refund_order(
            buyer_id=buyer,
            order_id=order_detail.order_id,
            amount_minor=5000,
            reason="1차 부분 환불 중복 클릭",
            idempotency_key="rf-key-1",
        )
        assert rf1_dup.refund_id == rf1.refund_id
        assert rf1_dup.order_detail.remaining_refundable_minor == quote.final_cash_krw - 5000

        # 7) 잔여 전액 환불 (amount_minor 생략 시 잔여액 자동 환불)
        rf2 = svc.refund_order(buyer_id=buyer, order_id=order_detail.order_id, reason="잔여 전액 환불")
        assert rf2.status == "COMPLETED"
        assert rf2.is_partial is False
        assert rf2.order_detail.status == "REFUNDED"
        assert rf2.order_detail.remaining_refundable_minor == 0
        assert rf2.settlement.total_net_gmv_krw == 0
        assert rf2.settlement.total_net_commission_krw == 0


def test_cancel_before_payment_revokes_active_approval_and_blocks_token():
    """결제 전 주문 취소 시 활성 승인이 자동 철회되어 기존 토큰 결제가 차단되어야 한다."""
    with CommerceDatabase(":memory:") as db:
        svc = UnifiedPurchaseFlowService(db)
        buyer = "buyer-cancel"
        offer = svc.search_offers("헤드폰").offers[0].raw_offer
        quote = svc.build_quote(buyer_id=buyer, offer=offer)
        order = svc.create_order_from_quote(buyer_id=buyer, quote=quote)
        apr = svc.issue_approval(buyer_id=buyer, order_id=order.order_id)

        cancelled = svc.cancel_order(buyer_id=buyer, order_id=order.order_id, reason="단순 변심")
        assert cancelled.status == "CANCELLED"
        assert cancelled.approvals[0]["status"] == "REVOKED"

        with pytest.raises(ValueError, match="철회된 구매 승인"):
            svc.execute_mock_payment(buyer_id=buyer, order_id=order.order_id, raw_token=apr.raw_token)


def test_price_drift_reapproval_and_3ds_additional_auth_and_failed_payment_retry():
    """가격 상승 재승인 + 3DS 거절 후 재승인·재결제 + 3DS 승인 확정 전이 검증."""
    with CommerceDatabase(":memory:") as db:
        svc = UnifiedPurchaseFlowService(db)
        buyer = "buyer-debug"
        offer = svc.search_offers("생수").offers[0].raw_offer
        quote = svc.build_quote(buyer_id=buyer, offer=offer)
        order = svc.create_order_from_quote(buyer_id=buyer, quote=quote)

        # 1) 가격 상승(+3,000원) → PRICE_DRIFT_EXCEEDED -> REAPPROVAL_REQUIRED
        apr1 = svc.issue_approval(buyer_id=buyer, order_id=order.order_id, max_krw_limit=quote.final_cash_krw)
        drift_price = quote.final_cash_krw + 3000
        drift_res = svc.execute_mock_payment(
            buyer_id=buyer,
            order_id=order.order_id,
            raw_token=apr1.raw_token,
            live_total_krw=drift_price,
        )
        assert drift_res.outcome.status == "PRICE_DRIFT_EXCEEDED"
        assert drift_res.order_detail.status == "REAPPROVAL_REQUIRED"

        # 2) 새 한도로 재승인 발급 → 3DS 추가 인증 요구 → 사용자가 거절 -> PAYMENT_FAILED
        apr2 = svc.issue_approval(buyer_id=buyer, order_id=order.order_id, max_krw_limit=drift_price)
        auth_res = svc.execute_mock_payment(
            buyer_id=buyer,
            order_id=order.order_id,
            raw_token=apr2.raw_token,
            live_total_krw=drift_price,
            pg_behavior="require_auth",
        )
        assert auth_res.outcome.status == "ADDITIONAL_AUTH_REQUIRED"
        assert "complete_auth" in auth_res.order_detail.available_actions

        declined_auth = svc.complete_additional_auth(buyer_id=buyer, order_id=order.order_id, approve=False)
        assert declined_auth.outcome.status == "PAYMENT_FAILED"
        assert "issue_approval" in declined_auth.order_detail.available_actions

        # 3) PAYMENT_FAILED 상태에서 재승인 발급 → 3DS 승인 완료 -> CONFIRMED
        apr3 = svc.issue_approval(buyer_id=buyer, order_id=order.order_id, max_krw_limit=drift_price)
        auth_res2 = svc.execute_mock_payment(
            buyer_id=buyer,
            order_id=order.order_id,
            raw_token=apr3.raw_token,
            live_total_krw=drift_price,
            pg_behavior="require_auth",
        )
        assert auth_res2.outcome.status == "ADDITIONAL_AUTH_REQUIRED"
        confirmed = svc.complete_additional_auth(buyer_id=buyer, order_id=order.order_id, approve=True)
        assert confirmed.outcome.status == "CONFIRMED"
        assert confirmed.order_detail.status == "CONFIRMED"


def test_failed_refund_does_not_reduce_remaining_refundable_amount():
    """실패한 환불 시도는 잔여 환불 한도를 차감하지 않고 재시도 성공 및 초과 차단까지 정확히 동작해야 한다."""
    with CommerceDatabase(":memory:") as db:
        svc = UnifiedPurchaseFlowService(db)
        buyer = "buyer-refund-bugfix"
        offer = svc.search_offers("생수").offers[0].raw_offer
        quote = svc.build_quote(buyer_id=buyer, offer=offer)
        order = svc.create_order_from_quote(buyer_id=buyer, quote=quote)
        apr = svc.issue_approval(buyer_id=buyer, order_id=order.order_id)
        svc.execute_mock_payment(buyer_id=buyer, order_id=order.order_id, raw_token=apr.raw_token)

        # 1) PG 환불 실패 시뮬레이션
        failed_rf = svc.refund_order(
            buyer_id=buyer,
            order_id=order.order_id,
            amount_minor=quote.final_cash_krw,
            reason="실패 시뮬레이션",
            pg_refund_behavior="fail",
        )
        assert failed_rf.status == "FAILED"
        assert failed_rf.order_detail.status == "CONFIRMED"
        assert failed_rf.order_detail.remaining_refundable_minor == quote.final_cash_krw
        assert any(log["action"] == "REFUND_FAILED" for log in failed_rf.order_detail.audit_logs)

        # 2) 동일 전액으로 재시도 시 정상 환불 성공
        ok_rf = svc.refund_order(
            buyer_id=buyer,
            order_id=order.order_id,
            amount_minor=quote.final_cash_krw,
            reason="정상 재시도 환불",
            pg_refund_behavior="succeed",
        )
        assert ok_rf.status == "COMPLETED"
        assert ok_rf.order_detail.status == "REFUNDED"
        assert ok_rf.order_detail.remaining_refundable_minor == 0


def test_fastapi_and_client_sdk_full_e2e_roundtrip_with_timeout_reconcile():
    """FastAPI + FccApiClient SDK로 검색→견적→주문→승인→타임아웃→대조→환불→디버그 트레이스 전 구간 검증."""
    app = create_app(":memory:")
    buyer = "buyer-sdk"

    with TestClient(app) as tc, FccApiClient("http://testserver", client=tc) as client:
        s_res = client.flow_search("만년필", market="US")
        assert len(s_res["offers"]) >= 1
        raw_offer = s_res["offers"][0]["raw_offer"]

        quote = client.flow_quote(
            {
                "buyer_id": buyer,
                "offer": raw_offer,
                "quantity": 1,
                "postal_code": "04320",
            }
        )
        assert quote["estimated_import_tax_krw"] >= 0

        created = client.create_order(
            {
                "buyer_id": buyer,
                "quote_id": quote["quote_id"],
                "product_key": quote["product_key"],
                "title": quote["title"],
                "seller": quote["seller"],
                "amount_minor": quote["final_amount_minor"],
                "total_krw": quote["final_cash_krw"],
                "currency": quote["currency"],
                "payment_route": quote["payment_route"],
                "is_affiliated": True,
                "commission_bps": 400,
            }
        )
        oid = created["order_id"]
        listed = client.list_orders(buyer)
        assert any(o["order_id"] == oid for o in listed["orders"])

        apr = client.issue_approval(oid, buyer_id=buyer, max_krw_limit=quote["final_cash_krw"])
        timed_out = client.execute_payment(
            oid,
            buyer_id=buyer,
            raw_token=apr["raw_token"],
            live_quote={
                "current_amount_minor": quote["final_amount_minor"],
                "current_total_krw": quote["final_cash_krw"],
                "currency": quote["currency"],
            },
            pg_behavior="timeout_after_charge",
        )
        assert timed_out["status"] == "RESULT_PENDING"

        rec = client.reconcile_payment(oid, buyer_id=buyer)
        assert rec["status"] == "CONFIRMED"

        rf = client.refund_order(oid, buyer_id=buyer, reason="SDK 전액 환불")
        assert rf["status"] == "COMPLETED"
        assert rf["remaining_refundable_minor"] == 0

        detail = client.get_order_detail(oid, buyer_id=buyer)
        assert detail["order_detail"]["status"] == "REFUNDED"
        trace = client.pg_debug_trace()
        assert len(trace["events"]) >= 3


def test_cli_e2e_flow_executes_cleanly(capsys):
    """CLI `e2e-flow` 커맨드가 검색→견적→주문→승인→3DS 가상결제→부분환불을 JSON으로 출력한다."""
    rc = cli_main(
        [
            "e2e-flow",
            "--query",
            "생수 두 묶음을 2만 원 안에서 포인트 아끼고 사줘",
            "--postal-code",
            "63000",
            "--pg-behavior",
            "require_auth",
            "--refund-ratio",
            "0.5",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["payment"]["status"] == "ADDITIONAL_AUTH_REQUIRED"
    assert out["followup"]["status"] == "CONFIRMED"
    assert out["refund"]["status"] == "COMPLETED"
    assert out["debug_snapshot"]["order_detail"]["status"] == "PARTIALLY_REFUNDED"
