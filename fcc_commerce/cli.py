"""FCC 261122 통합 CLI 진입점.

사용 예:
  python -m fcc_commerce.cli parse "생수 두 묶음을 금요일까지 2만 원 안에서 사줘"
  python -m fcc_commerce.cli benchmark-bias
  python -m fcc_commerce.cli customs 185 --intl-shipping 25 --category electronics
  python -m fcc_commerce.cli serve-api --port 8000
  python -m fcc_commerce.cli serve-mcp
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from decimal import Decimal

from fcc_commerce.benchmark_perf import run_performance_benchmark
from fcc_commerce.bias_benchmark import run_framing_bias_benchmark
from fcc_commerce.bundle_optimizer import run_bundle_optimizer_demo
from fcc_commerce.card_catalog_loader import audit_reference_catalogs
from fcc_commerce.checkout_pipeline import run_full_lifecycle_demo
from fcc_commerce.cross_border import estimate_korean_import_tax
from fcc_commerce.evalops_hallucination import render_evalops_markdown, run_hallucination_evalops_suite
from fcc_commerce.kms_provider import run_kms_rotation_demo
from fcc_commerce.kr_shipping_rules import estimate_kr_domestic_shipping
from fcc_commerce.llm_bias_eval import render_multi_model_markdown, run_multi_model_bias_suite
from fcc_commerce.load_tester import run_inprocess_load_benchmark
from fcc_commerce.nl_parser import parse_purchase_request
from fcc_commerce.observability import render_prometheus_metrics
from fcc_commerce.purchase_flow import UnifiedPurchaseFlowService
from fcc_commerce.repository import CommerceDatabase
from fcc_commerce.scenario_runner import run_all_compliance_scenarios
from fcc_commerce.scheduler import DurableCommerceScheduler
from fcc_commerce.voice_stt import normalize_korean_voice_transcript


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fcc-commerce", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_parse = sub.add_parser("parse", help="자연어 한국어 구매 요청 구조화")
    p_parse.add_argument("text")

    sub.add_parser("benchmark-bias", help="무료배송 표현·순서 편향 24회 벤치마크 실행")
    p_mm = sub.add_parser("benchmark-models", help="다중 모델 표현·순서 편향 비교 리포트 실행")
    p_mm.add_argument("--json", action="store_true", dest="as_json", help="JSON 형식으로 출력")
    sub.add_parser("benchmark-perf", help="Rust(.fast/) 핫패스 및 비교·매칭 엔진 성능 측정")
    sub.add_parser("verify-all", help="설계 문서 1~5단계 12개 핵심 완료 기준 일괄 검증")
    sub.add_parser("audit-catalogs", help="reference_data 기준표 최신성 및 만료 규칙 감사")
    sub.add_parser("lifecycle-demo", help="1~5단계 풀 라이프사이클(승인·합배송·부분환불·정산) 데모 실행")
    p_e2e = sub.add_parser(
        "e2e-flow",
        help="검색→견적/결제최적화→주문→승인→가상결제(장애/3DS/지연)→환불·정산 통합 디버그 실행",
    )
    p_e2e.add_argument("--query", default="생수 두 묶음을 2만 원 안에서 포인트 아끼고 사줘")
    p_e2e.add_argument("--market", default="ALL")
    p_e2e.add_argument("--postal-code", default="04320")
    p_e2e.add_argument("--buyer-id", default="buyer-debug")
    p_e2e.add_argument(
        "--pg-behavior",
        choices=(
            "approve",
            "confirmed",
            "timeout_after_charge",
            "pending_confirmations",
            "require_auth",
            "decline",
            "reverted",
            "underpaid",
            "wrong_contract",
            "wrong_recipient",
        ),
        default="approve",
    )
    p_e2e.add_argument("--payment-route", default="card", help="결제 수단 (card | stablecoin | usdc_base_sepolia 등)")
    p_e2e.add_argument("--stablecoin-symbol", default=None, choices=("USDC", "USDT", "EURC", "JPYC"))
    p_e2e.add_argument("--stablecoin-chain", default=None, choices=("base_sepolia", "base", "polygon", "ethereum"))
    p_e2e.add_argument("--held-stablecoin", type=Decimal, default=Decimal("0"), help="보유 스테이블코인 잔고")
    p_e2e.add_argument("--advance-blocks", type=int, default=12, help="온체인 컨펌 대기 해소 시 전진할 가상 블록 수")
    p_e2e.add_argument("--price-drift-krw", type=int, default=0, help="승인 후 가격 상승 시뮬레이션(+원)")
    p_e2e.add_argument("--refund-ratio", type=float, default=0.5, help="확정 후 환불 비율 (0~1, 0이면 환불 생략)")
    sub.add_parser("kms-rotate-demo", help="다중 버전 KMS 키 회전 및 DEK 재래핑·타 주문 차단 데모 실행")
    sub.add_parser("scheduler-demo", help="내구성 반복 구매·가격 알림·통관 리마인더 스케줄러 틱 데모 실행")
    sub.add_parser("bundle-demo", help="다품목 장바구니·무료배송·쿠폰·해외 면세 분할 전역 최적화 데모 실행")
    sub.add_parser("metrics", help="Prometheus 텍스트 포맷 관측성·서킷 브레이커 메트릭 출력")

    p_eval = sub.add_parser("eval-hallucination", help="LLM 환각·거절 정확도 EvalOps 벤치마크 실행")
    p_eval.add_argument("--json", action="store_true", dest="as_json", help="JSON 형식으로 출력")

    p_load = sub.add_parser("load-bench", help="멀티스레드 동시 주문·중복 승인 공격 차단 부하 벤치마크 실행")
    p_load.add_argument("--workers", type=int, default=6)
    p_load.add_argument("--ops-per-worker", type=int, default=15)

    p_voice = sub.add_parser("normalize-voice", help="한국어 음성 인식 모델명·규격 자동 보정")
    p_voice.add_argument("text")

    p_ship = sub.add_parser("shipping-eta", help="한국 우편번호 도서산간 추가배송비 및 도착 예정일 계산")
    p_ship.add_argument("postal_code", help="5자리 한국 우편번호 (예: 04320, 63000)")
    p_ship.add_argument("--base-fee", type=int, default=3000)
    p_ship.add_argument("--cutoff", default="15:00")

    p_customs = sub.add_parser("customs", help="한국 해외직구 관부가세 추정")
    p_customs.add_argument("goods_usd", type=Decimal)
    p_customs.add_argument("--intl-shipping", type=Decimal, default=Decimal("0"))
    p_customs.add_argument("--usd-krw", type=Decimal, default=Decimal("1400"))
    p_customs.add_argument("--country", default="US")
    p_customs.add_argument("--category", default="general")

    p_api = sub.add_parser("serve-api", help="FastAPI REST 서버 실행")
    p_api.add_argument("--host", default="127.0.0.1")
    p_api.add_argument("--port", type=int, default=8000)

    p_mcp = sub.add_parser("serve-mcp", help="MCP 2.0 에이전트 서버 실행 (stdio)")
    p_mcp.add_argument("--enable-execution", action="store_true", help="주문/결제 실행 도구 노출 (기본 비활성)")

    args = parser.parse_args(argv)
    if args.command == "parse":
        res = parse_purchase_request(args.text)
        print(json.dumps(res.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0
    if args.command == "benchmark-bias":
        rep = run_framing_bias_benchmark()
        print(json.dumps(rep.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0 if rep.passed else 1
    if args.command == "benchmark-models":
        model_report = run_multi_model_bias_suite()
        if args.as_json:
            print(json.dumps(model_report.model_dump(mode="json"), ensure_ascii=False, indent=2))
        else:
            print(render_multi_model_markdown(model_report))
        return 0
    if args.command == "benchmark-perf":
        perf = run_performance_benchmark()
        print(json.dumps(perf.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0
    if args.command == "verify-all":
        comp = run_all_compliance_scenarios()
        print(json.dumps(comp.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0 if comp.all_passed else 1
    if args.command == "audit-catalogs":
        audit = audit_reference_catalogs()
        print(json.dumps(audit.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0
    if args.command == "lifecycle-demo":
        demo = run_full_lifecycle_demo()
        print(json.dumps(demo.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0
    if args.command == "e2e-flow":
        with CommerceDatabase(":memory:") as db:
            svc = UnifiedPurchaseFlowService(db)
            search_res = svc.search_offers(args.query, market=args.market)
            if not search_res.offers:
                print(json.dumps({"error": "검색 후보가 없습니다."}, ensure_ascii=False, indent=2))
                return 1
            chosen = search_res.offers[0]
            quote = svc.build_quote(
                buyer_id=args.buyer_id,
                offer=chosen.raw_offer,
                quantity=search_res.parsed_request.requested_quantity,
                postal_code=args.postal_code,
                common_coupon_krw=1000,
                extra_coupon_krw=2000,
                approved_points=3000,
                actual_points=3000,
                budget_krw=search_res.parsed_request.budget_krw,
                point_policy=search_res.parsed_request.point_policy,
                payment_route=args.payment_route,
                stablecoin_symbol=args.stablecoin_symbol,
                stablecoin_chain=args.stablecoin_chain,
                held_stablecoin_balance=args.held_stablecoin,
            )
            order_detail = svc.create_order_from_quote(buyer_id=args.buyer_id, quote=quote)
            apr = svc.issue_approval(buyer_id=args.buyer_id, order_id=order_detail.order_id)
            pay_res = svc.execute_mock_payment(
                buyer_id=args.buyer_id,
                order_id=order_detail.order_id,
                raw_token=apr.raw_token,
                live_total_krw=quote.final_cash_krw + args.price_drift_krw,
                pg_behavior=args.pg_behavior,
                stablecoin_chain=args.stablecoin_chain,
            )
            followup = None
            if pay_res.outcome.status == "RESULT_PENDING":
                followup = svc.reconcile_payment(
                    buyer_id=args.buyer_id,
                    order_id=order_detail.order_id,
                    advance_blocks=args.advance_blocks,
                    chain=args.stablecoin_chain,
                ).outcome.model_dump(mode="json")
            elif pay_res.outcome.status == "ADDITIONAL_AUTH_REQUIRED":
                followup = svc.complete_additional_auth(
                    buyer_id=args.buyer_id,
                    order_id=order_detail.order_id,
                    approve=True,
                ).outcome.model_dump(mode="json")

            refund_out = None
            latest_detail = svc.engine.get_order_detail(args.buyer_id, order_detail.order_id)
            if latest_detail.status == "CONFIRMED" and args.refund_ratio > 0:
                rf_amt = max(1, int(round(latest_detail.remaining_refundable_minor * min(1.0, args.refund_ratio))))
                rf = svc.refund_order(
                    buyer_id=args.buyer_id,
                    order_id=order_detail.order_id,
                    amount_minor=rf_amt,
                    reason=f"CLI 디버그 환불 ({args.refund_ratio:.0%})",
                    idempotency_key="cli-e2e-refund-1",
                )
                refund_out = {
                    "refund_id": rf.refund_id,
                    "amount_minor": rf.amount_minor,
                    "is_partial": rf.is_partial,
                    "status": rf.status,
                }

            payload = {
                "search": {
                    "source_mode": search_res.source_mode,
                    "selected_title": chosen.title,
                    "selected_seller": chosen.seller,
                    "candidate_count": len(search_res.offers),
                },
                "quote": {
                    "quote_id": quote.quote_id,
                    "zone_label": quote.zone_label,
                    "final_cash_krw": quote.final_cash_krw,
                    "final_points_used_krw": quote.final_points_used_krw,
                },
                "payment": pay_res.outcome.model_dump(mode="json"),
                "followup": followup,
                "refund": refund_out,
                "debug_snapshot": svc.get_debug_snapshot(args.buyer_id, order_detail.order_id),
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
    if args.command == "kms-rotate-demo":
        rot = run_kms_rotation_demo()
        print(json.dumps(rot.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0 if rot.plaintext_preserved and rot.cross_order_blocked else 1
    if args.command == "normalize-voice":
        norm = normalize_korean_voice_transcript(args.text)
        print(json.dumps(norm.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0
    if args.command == "scheduler-demo":
        with CommerceDatabase(":memory:") as db:
            sched = DurableCommerceScheduler(db)
            now = datetime.now(timezone.utc)
            plan = sched.order_engine.create_recurring_plan(
                buyer_id="buyer-demo",
                product_key="water-2l",
                title="생수 2L x 6병",
                seller="국내마트A",
                max_krw_per_cycle=20000,
            )
            sched.enqueue_job(
                job_type="RECURRING_CYCLE",
                buyer_id="buyer-demo",
                target_ref=plan.plan_id,
                run_at=now,
                payload={"current_total_krw": 15900},
            )
            tick = sched.run_due_jobs(now=now)
            print(json.dumps(tick.model_dump(mode="json"), ensure_ascii=False, indent=2))
            return 0 if tick.succeeded_count == 1 else 1
    if args.command == "bundle-demo":
        bundle = run_bundle_optimizer_demo()
        print(json.dumps(bundle.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0
    if args.command == "metrics":
        print(render_prometheus_metrics(), end="")
        return 0
    if args.command == "eval-hallucination":
        evaluation = run_hallucination_evalops_suite()
        if args.as_json:
            print(json.dumps(evaluation.model_dump(mode="json"), ensure_ascii=False, indent=2))
        else:
            print(render_evalops_markdown(evaluation))
        grounded = next((m for m in evaluation.models if m.model_name == "FCC-Grounded-Agent"), None)
        return 0 if (grounded and grounded.overall_passed) else 1
    if args.command == "load-bench":
        lb = run_inprocess_load_benchmark(workers=args.workers, ops_per_worker=args.ops_per_worker)
        print(json.dumps(lb.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0 if lb.zero_double_charge else 1
    if args.command == "shipping-eta":
        est = estimate_kr_domestic_shipping(
            postal_code=args.postal_code,
            base_shipping_krw=args.base_fee,
            cutoff_kst=args.cutoff,
        )
        print(json.dumps(est.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0
    if args.command == "customs":
        tax = estimate_korean_import_tax(
            goods_and_local_usd=args.goods_usd,
            intl_shipping_usd=args.intl_shipping,
            usd_to_krw=args.usd_krw,
            dispatch_country=args.country,
            category=args.category,
        )
        print(json.dumps(tax.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0
    if args.command == "serve-api":
        import uvicorn

        uvicorn.run("fcc_commerce.api_server:app", host=args.host, port=args.port)
        return 0
    if args.command == "serve-mcp":
        from fcc_commerce.mcp_server import build_mcp_server

        server = build_mcp_server(enable_execution_tools=args.enable_execution)
        server.run(transport="stdio")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
