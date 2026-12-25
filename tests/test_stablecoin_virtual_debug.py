"""멀티 스테이블코인(USDC·USDT·EURC·JPYC) 가상 온체인 결제·컨펌 대조·장애 주입·역송금 환불 E2E 테스트."""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from fcc_commerce.api_client import FccApiClient  # noqa: E402
from fcc_commerce.api_server import create_app  # noqa: E402
from fcc_commerce.cli import main as cli_main  # noqa: E402
from fcc_commerce.onchain_verifier import order_minor_to_onchain_raw  # noqa: E402
from fcc_commerce.purchase_flow import UnifiedPurchaseFlowService  # noqa: E402
from fcc_commerce.repository import CommerceDatabase  # noqa: E402


def test_usdc_happy_path_and_reverse_onchain_refund():
    """USDC(Base Sepolia) 견적→주문→승인→가상 온체인 확정→부분/전액 역송금 환불 검증."""
    with CommerceDatabase(":memory:") as db:
        svc = UnifiedPurchaseFlowService(db)
        buyer = "buyer-usdc"

        s_res = svc.search_offers("USDC", market="STABLECOIN")
        assert len(s_res.offers) == 1
        assert s_res.offers[0].currency == "USDC"

        quote = svc.build_quote(
            buyer_id=buyer,
            offer=s_res.offers[0].raw_offer,
            quantity=1,
            postal_code="04320",
            held_stablecoin_balance=Decimal("100"),
            topup_fee_bps=50,
            network_gas_krw=300,
        )
        assert quote.currency == "USDC"
        assert quote.payment_route == "usdc_base_sepolia"
        assert quote.final_amount_minor == 280_000_000  # 265 + 15 USDC (6 decimals)
        sc_meta = quote.debug_breakdown["stablecoin"]
        assert sc_meta["chain"] == "base_sepolia"
        assert sc_meta["expected_onchain_raw"] == "280000000"
        assert len(sc_meta["comparison_paths"]) == 2

        order = svc.create_order_from_quote(buyer_id=buyer, quote=quote)
        apr = svc.issue_approval(buyer_id=buyer, order_id=order.order_id)
        pay = svc.execute_mock_payment(
            buyer_id=buyer,
            order_id=order.order_id,
            raw_token=apr.raw_token,
            pg_behavior="confirmed",
        )
        assert pay.outcome.status == "CONFIRMED"
        assert (pay.outcome.tx_id or "").startswith("0x")

        receipts = svc.get_onchain_receipts(order_id=order.order_id)
        assert len(receipts) == 1
        assert receipts[0]["verification"]["status"] == "CONFIRMED"
        assert receipts[0]["verification"]["matched_transfer"]["amount_raw"] == 280_000_000

        # 50% 부분 역송금 환불
        rf1 = svc.refund_order(
            buyer_id=buyer,
            order_id=order.order_id,
            amount_minor=140_000_000,
            reason="USDC 부분 역송금 환불",
        )
        assert rf1.status == "COMPLETED"
        assert rf1.order_detail.status == "PARTIALLY_REFUNDED"
        assert rf1.order_detail.remaining_refundable_minor == 140_000_000

        # 잔여 전액 역송금 환불
        rf2 = svc.refund_order(buyer_id=buyer, order_id=order.order_id, reason="USDC 잔여 전액 환불")
        assert rf2.status == "COMPLETED"
        assert rf2.order_detail.status == "REFUNDED"
        assert rf2.order_detail.remaining_refundable_minor == 0

        all_recs = svc.get_onchain_receipts(order_id=order.order_id)
        assert len(all_recs) == 3  # 1 payment + 2 reverse refunds
        assert [r["kind"] for r in all_recs] == ["payment", "refund", "refund"]
        assert all(r["verification"]["verified"] for r in all_recs)


def test_jpyc_polygon_18_decimals_and_pending_confirmations_block_advancement():
    """JPYC(Polygon, 주문 0자리 ↔ 온체인 18자리) 컨펌 대기 → 블록 부족 재대조 → 블록 채굴 후 확정."""
    assert order_minor_to_onchain_raw(14000, "JPYC", "polygon") == 14000 * (10**18)

    with CommerceDatabase(":memory:") as db:
        svc = UnifiedPurchaseFlowService(db)
        buyer = "buyer-jpyc"

        s_res = svc.search_offers("JPYC", market="STABLECOIN")
        assert len(s_res.offers) == 1
        assert s_res.offers[0].currency == "JPYC"

        quote = svc.build_quote(buyer_id=buyer, offer=s_res.offers[0].raw_offer, quantity=1)
        assert quote.currency == "JPYC"
        assert quote.payment_route == "jpyc_polygon"
        assert quote.final_amount_minor == 14000
        assert quote.debug_breakdown["stablecoin"]["onchain_decimals"] == 18
        assert quote.debug_breakdown["stablecoin"]["expected_onchain_raw"] == str(14000 * 10**18)

        order = svc.create_order_from_quote(buyer_id=buyer, quote=quote)
        apr = svc.issue_approval(buyer_id=buyer, order_id=order.order_id)

        # 1) 1컨펌(Polygon 요구 12컨펌 미만) → RESULT_PENDING
        pending = svc.execute_mock_payment(
            buyer_id=buyer,
            order_id=order.order_id,
            raw_token=apr.raw_token,
            pg_behavior="pending_confirmations",
        )
        assert pending.outcome.status == "RESULT_PENDING"
        assert (pending.outcome.tx_id or "").startswith("0x")
        assert "1/12" in pending.outcome.message

        # 2) 블록을 3개만 전진시켜 대조 → 여전히 부족(4/12), RESULT_PENDING 유지
        still_pending = svc.reconcile_payment(
            buyer_id=buyer,
            order_id=order.order_id,
            advance_blocks=3,
        )
        assert still_pending.outcome.status == "RESULT_PENDING"
        assert "4/12" in still_pending.outcome.message

        # 3) 블록을 10개 더 전진시켜 대조 → 14/12 컨펌 충족 → CONFIRMED 1회 확정
        confirmed = svc.reconcile_payment(
            buyer_id=buyer,
            order_id=order.order_id,
            advance_blocks=10,
        )
        assert confirmed.outcome.status == "CONFIRMED"
        assert confirmed.order_detail.status == "CONFIRMED"

        recs = svc.get_onchain_receipts(order_id=order.order_id)
        assert recs[0]["verification"]["confirmations"] == 14
        assert recs[0]["verification"]["verified"] is True


@pytest.mark.parametrize("fault", ["reverted", "underpaid", "wrong_contract", "wrong_recipient"])
def test_eurc_base_onchain_fault_injections_rejected_and_recoverable(fault: str):
    """EURC(Base) 온체인 장애(revert / 소액입금 / 잘못된 컨트랙트 / 오전송)가 정확히 차단되고 재시도로 복구된다."""
    with CommerceDatabase(":memory:") as db:
        svc = UnifiedPurchaseFlowService(db)
        buyer = f"buyer-eurc-{fault}"

        s_res = svc.search_offers("EURC", market="STABLECOIN")
        assert len(s_res.offers) == 1
        quote = svc.build_quote(buyer_id=buyer, offer=s_res.offers[0].raw_offer, quantity=1)
        assert quote.currency == "EURC"
        assert quote.payment_route == "eurc_base"
        assert quote.final_amount_minor == 138_000_000  # 120 + 18 EURC

        order = svc.create_order_from_quote(buyer_id=buyer, quote=quote)
        apr1 = svc.issue_approval(buyer_id=buyer, order_id=order.order_id)
        failed = svc.execute_mock_payment(
            buyer_id=buyer,
            order_id=order.order_id,
            raw_token=apr1.raw_token,
            pg_behavior=fault,
        )
        assert failed.outcome.status == "PAYMENT_FAILED"
        assert failed.order_detail.status == "PAYMENT_FAILED"
        assert (failed.outcome.tx_id or "").startswith("0x")
        rec = svc.get_onchain_receipts(tx_hash=failed.outcome.tx_id)[0]
        assert rec["verification"]["verified"] is False

        # 실패 주문 재승인 후 정상 컨펌 재시도
        apr2 = svc.issue_approval(buyer_id=buyer, order_id=order.order_id)
        ok = svc.execute_mock_payment(
            buyer_id=buyer,
            order_id=order.order_id,
            raw_token=apr2.raw_token,
            pg_behavior="confirmed",
        )
        assert ok.outcome.status == "CONFIRMED"
        assert ok.order_detail.status == "CONFIRMED"


def test_usdt_polygon_wallet_signature_and_refund_revert_retry():
    """USDT(Polygon) 지갑 서명(require_auth) → 서명 승인 → 역송금 환불 revert 실패 → 정상 재시도."""
    with CommerceDatabase(":memory:") as db:
        svc = UnifiedPurchaseFlowService(db)
        buyer = "buyer-usdt"

        s_res = svc.search_offers("USDT", market="STABLECOIN")
        assert len(s_res.offers) == 1
        quote = svc.build_quote(
            buyer_id=buyer,
            offer=s_res.offers[0].raw_offer,
            quantity=1,
            held_stablecoin_balance=Decimal("50"),
            network_gas_krw=150,
        )
        assert quote.currency == "USDT"
        assert quote.payment_route == "usdt_polygon"
        assert quote.final_amount_minor == 50_000_000
        assert "디지털" in quote.zone_label

        order = svc.create_order_from_quote(buyer_id=buyer, quote=quote)
        apr = svc.issue_approval(buyer_id=buyer, order_id=order.order_id)

        # 지갑 서명 대기
        auth_req = svc.execute_mock_payment(
            buyer_id=buyer,
            order_id=order.order_id,
            raw_token=apr.raw_token,
            pg_behavior="require_auth",
        )
        assert auth_req.outcome.status == "ADDITIONAL_AUTH_REQUIRED"
        assert (auth_req.outcome.auth_redirect_url or "").startswith("wallet://sign/polygon/USDT/")

        # 서명 완료 → 온체인 브로드캐스트 & 확정
        signed = svc.complete_additional_auth(buyer_id=buyer, order_id=order.order_id, approve=True)
        assert signed.outcome.status == "CONFIRMED"
        assert (signed.outcome.tx_id or "").startswith("0x")

        # 환불 트랜잭션 revert 시뮬레이션 → 잔여 환불액 보존
        rf_fail = svc.refund_order(
            buyer_id=buyer,
            order_id=order.order_id,
            amount_minor=50_000_000,
            reason="가스 부족 revert 테스트",
            pg_refund_behavior="fail",
        )
        assert rf_fail.status == "FAILED"
        assert rf_fail.order_detail.remaining_refundable_minor == 50_000_000

        # 정상 재시도 환불 성공
        rf_ok = svc.refund_order(
            buyer_id=buyer,
            order_id=order.order_id,
            amount_minor=50_000_000,
            reason="USDT 역송금 재시도",
            pg_refund_behavior="succeed",
        )
        assert rf_ok.status == "COMPLETED"
        assert rf_ok.order_detail.status == "REFUNDED"
        assert rf_ok.order_detail.remaining_refundable_minor == 0


def test_fastapi_sdk_and_cli_stablecoin_onchain_debug_endpoints():
    """FastAPI + FccApiClient + CLI로 멀티 스테이블코인 온체인 블록 전진/영수증 조회 E2E 검증."""
    app = create_app(":memory:")
    buyer = "buyer-sc-api"

    with TestClient(app) as tc, FccApiClient("http://testserver", client=tc) as client:
        s_res = client.flow_search("JPYC", market="STABLECOIN")
        assert len(s_res["offers"]) == 1
        quote = client.flow_quote(
            {
                "buyer_id": buyer,
                "offer": s_res["offers"][0]["raw_offer"],
                "quantity": 1,
                "held_stablecoin_balance": "5000",
                "network_gas_krw": 200,
            }
        )
        assert quote["currency"] == "JPYC"
        assert quote["debug_breakdown"]["stablecoin"]["chain"] == "polygon"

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
                "commission_bps": 300,
            }
        )
        oid = created["order_id"]
        apr = client.issue_approval(oid, buyer_id=buyer, max_krw_limit=quote["final_cash_krw"])
        pend = client.execute_payment(
            oid,
            buyer_id=buyer,
            raw_token=apr["raw_token"],
            live_quote={
                "current_amount_minor": quote["final_amount_minor"],
                "current_total_krw": quote["final_cash_krw"],
                "currency": "JPYC",
            },
            pg_behavior="pending_confirmations",
        )
        assert pend["status"] == "RESULT_PENDING"

        adv = client.advance_onchain_blocks("polygon", blocks=12)
        assert adv["chain"] == "polygon"
        assert adv["advanced_blocks"] == 12

        rec = client.reconcile_payment(oid, buyer_id=buyer)
        assert rec["status"] == "CONFIRMED"

        receipts_resp = client.onchain_debug_receipts(order_id=oid)
        assert len(receipts_resp["receipts"]) == 1
        assert receipts_resp["receipts"][0]["verification"]["verified"] is True


def test_cli_e2e_flow_jpyc_pending_confirmations_and_refund(capsys):
    """CLI `e2e-flow`가 스테이블코인(JPYC) 컨펌 대기 → 블록 전진 대조 → 부분 환불을 JSON으로 출력한다."""
    rc = cli_main(
        [
            "e2e-flow",
            "--market",
            "STABLECOIN",
            "--query",
            "JPYC",
            "--pg-behavior",
            "pending_confirmations",
            "--advance-blocks",
            "12",
            "--refund-ratio",
            "0.5",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["payment"]["status"] == "RESULT_PENDING"
    assert out["followup"]["status"] == "CONFIRMED"
    assert out["refund"]["status"] == "COMPLETED"
    assert len(out["debug_snapshot"]["onchain_receipts"]) == 2
    assert out["debug_snapshot"]["order_detail"]["status"] == "PARTIALLY_REFUNDED"
