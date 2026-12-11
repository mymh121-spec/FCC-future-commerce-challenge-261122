"""Wave 8 종합 테스트: 퍼지 매칭, Luhn PII, KMS 회전·Vault, ERC-20, Playwright/HTML, 스케줄러, 음성 보정."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import selectors
import time
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from cryptography.exceptions import InvalidTag

from fcc_commerce.api_client import FccApiClient
from fcc_commerce.api_server import create_app
from fcc_commerce.browser_verifier import (
    extract_structured_offer_from_html,
    snapshot_to_canonical_candidate,
    verify_storefront_page,
)
from fcc_commerce.cli import main as cli_main
from fcc_commerce.kms_provider import (
    RotatingEnvelopeCipher,
    VaultTransitKmsAdapter,
    run_kms_rotation_demo,
)
from fcc_commerce.mcp_server import build_mcp_server
from fcc_commerce.models import AvailabilityStatus
from fcc_commerce.onchain_verifier import (
    ERC20_TRANSFER_TOPIC0,
    STABLECOIN_CONTRACTS,
    JsonRpcOnchainClient,
    decode_erc20_transfer_log,
    verify_onchain_receipt,
)
from fcc_commerce.pg_adapters import MockPaymentGateway
from fcc_commerce.pii_guard import analyze_pii_entities, is_valid_luhn
from fcc_commerce.product_matcher import MatchableItem, MatchDecision, compare_product_identity
from fcc_commerce.repository import CommerceDatabase
from fcc_commerce.scheduler import DurableCommerceScheduler
from fcc_commerce.sqlite_migrations import CURRENT_SCHEMA_VERSION, check_database_health
from fcc_commerce.voice_stt import normalize_korean_voice_transcript


class _NoSocketSelector(selectors.BaseSelector):
    def register(self, fileobj, events, data=None):
        return selectors.SelectorKey(fileobj, 0, events, data)

    def unregister(self, fileobj):
        return selectors.SelectorKey(fileobj, 0, 0, None)

    def select(self, timeout=None):
        if timeout and timeout > 0:
            time.sleep(min(timeout, 0.02))
        return []

    def get_map(self):
        return {}


class _SocketlessLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        super().__init__(selector=_NoSocketSelector())

    def _make_self_pipe(self):
        self._ssock = None
        self._csock = None

    def _close_self_pipe(self):
        pass

    def _write_to_self(self, data=b"\0"):
        pass


def _run_async(coro):
    loop = _SocketlessLoop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(None)


def _asgi(app, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    import anyio.to_thread

    body = json.dumps(payload).encode("utf-8") if payload is not None else b""
    headers = [(b"host", b"testserver")]
    if payload is not None:
        headers.append((b"content-type", b"application/json"))
        headers.append((b"content-length", str(len(body)).encode("ascii")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    sent = False
    status_code = 500
    chunks: list[bytes] = []

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(msg):
        nonlocal status_code
        if msg["type"] == "http.response.start":
            status_code = msg["status"]
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    async def _inline(func, *args, **kwargs):
        return func(*args)

    with patch.object(anyio.to_thread, "run_sync", _inline):
        _run_async(app(scope, receive, send))
    return status_code, json.loads(b"".join(chunks).decode("utf-8"))


def _make_erc20_receipt(
    *,
    contract: str,
    sender: str,
    recipient: str,
    amount_raw: int,
    block_number: int = 1000,
    status: str = "0x1",
) -> dict:
    pad_sender = "0x" + sender.lower().removeprefix("0x").rjust(64, "0")
    pad_recipient = "0x" + recipient.lower().removeprefix("0x").rjust(64, "0")
    data_hex = "0x" + amount_raw.to_bytes(32, "big").hex()
    return {
        "transactionHash": "0x" + "ab" * 32,
        "status": status,
        "blockNumber": hex(block_number),
        "logs": [
            {
                "address": contract,
                "topics": [ERC20_TRANSFER_TOPIC0, pad_sender, pad_recipient],
                "data": data_hex,
            }
        ],
    }


def test_multilingual_fuzzy_matcher_and_hyphenless_model_codes():
    lamy_kr = MatchableItem(item_id="kr", title="라미 사파리 만년필 블랙 정품", market="KR")
    lamy_en = MatchableItem(item_id="de", title="LAMY Safari Fountain Pen Black", market="DE")
    res_lamy = compare_product_identity(lamy_kr, lamy_en)
    assert res_lamy.decision == MatchDecision.CONFIRMED_MATCH
    assert res_lamy.confidence >= 0.9

    xm5_no_dash = MatchableItem(item_id="a", title="소니 WH1000XM5 헤드폰", market="KR")
    xm5_dash = MatchableItem(item_id="b", title="Sony WH-1000XM5 Headphones", market="US")
    res_xm5 = compare_product_identity(xm5_no_dash, xm5_dash)
    assert res_xm5.decision == MatchDecision.CONFIRMED_MATCH
    assert res_xm5.match_basis == "exact_model_code"


def test_pii_analyzer_luhn_checksum_and_extended_korean_entities():
    assert is_valid_luhn("4111-1111-1111-1111") is True
    assert is_valid_luhn("1234-5678-9012-3456") is False  # 일반 16자리 주문번호 오탐 차단

    sample = (
        "주문번호 1234-5678-9012-3456 / 카드 4111-1111-1111-1111 / 통관부호 P260123456789 / "
        "이메일 buyer@example.com / 계좌 110-123-456789 / 주소 서울특별시 용산구 한강대로 405"
    )
    report = analyze_pii_entities(sample, strict_luhn=True)
    assert "1234-5678-9012-3456" in report.redacted_text  # Luhn 실패 숫자는 보존
    assert "4111-1111-1111-1111" not in report.redacted_text
    assert "P260123456789" not in report.redacted_text
    assert "buyer@example.com" not in report.redacted_text
    assert "110-123-456789" not in report.redacted_text
    assert "한강대로 405" not in report.redacted_text
    assert set(report.detected_types) >= {"CARD_NUMBER", "PCCC", "EMAIL", "KR_BANK_ACCOUNT", "KR_ROAD_ADDRESS"}


def test_kms_key_rotation_rewrap_and_vault_transit_adapter():
    summary = run_kms_rotation_demo()
    assert summary.previous_key_id == "kms-kek-v1"
    assert summary.active_key_id == "kms-kek-v2"
    assert summary.rewrapped_key_id == "kms-kek-v2"
    assert summary.plaintext_preserved is True
    assert summary.cross_order_blocked is True

    cipher = RotatingEnvelopeCipher()
    env = cipher.seal("민감주소", buyer_id="b1", order_id="o1", field_purpose="address")
    with pytest.raises(InvalidTag):
        cipher.open(env, buyer_id="b2", order_id="o1", field_purpose="address")

    # HashiCorp Vault Transit mock transport (503 1회 재시도 포함)
    calls = {"encrypt": 0}

    def vault_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode("utf-8"))
        if "/encrypt/" in path:
            calls["encrypt"] += 1
            if calls["encrypt"] == 1:
                return httpx.Response(503, json={"errors": ["sealed temporarily"]})
            return httpx.Response(200, json={"data": {"ciphertext": f"vault:v1:{body['plaintext']}"}})
        if "/rewrap/" in path:
            raw = body["ciphertext"].split(":", 2)[2]
            return httpx.Response(200, json={"data": {"ciphertext": f"vault:v2:{raw}"}})
        if "/decrypt/" in path:
            raw = body["ciphertext"].split(":", 2)[2]
            return httpx.Response(200, json={"data": {"plaintext": raw}})
        return httpx.Response(404)

    vault = VaultTransitKmsAdapter(
        vault_addr="https://vault.internal:8200",
        token="hvs.test-token",
        transport=httpx.MockTransport(vault_handler),
    )
    ct1 = vault.encrypt_bytes(b"P260123456789", context=b"order:1")
    assert ct1.startswith("vault:v1:") and calls["encrypt"] == 2
    ct2 = vault.rewrap_ciphertext(ct1, context=b"order:1")
    assert ct2.startswith("vault:v2:")
    assert vault.decrypt_bytes(ct2, context=b"order:1") == b"P260123456789"
    assert base64.b64encode(b"P260123456789").decode("ascii") in ct2


def test_multichain_erc20_verifier_and_jsonrpc_client():
    spec = STABLECOIN_CONTRACTS[("base_sepolia", "USDC")]
    sender = "0x1111111111111111111111111111111111111111"
    recipient = "0x2222222222222222222222222222222222222222"
    receipt = _make_erc20_receipt(
        contract=spec.contract_address,
        sender=sender,
        recipient=recipient,
        amount_raw=50_000_000,  # 50.000000 USDC
        block_number=1000,
    )
    decoded = decode_erc20_transfer_log(receipt["logs"][0])
    assert decoded is not None and decoded.amount_raw == 50_000_000

    # 컨펌 충분 (1002 - 1000 + 1 = 3 >= 2)
    ok = verify_onchain_receipt(
        receipt,
        chain="base_sepolia",
        token_symbol="USDC",
        expected_recipient=recipient,
        expected_amount_raw=50_000_000,
        latest_block_number=1002,
    )
    assert ok.verified is True and ok.status == "CONFIRMED" and ok.human_amount == "50.000000"

    # 컨펌 부족 (1000 - 1000 + 1 = 1 < 2)
    pending = verify_onchain_receipt(
        receipt,
        chain="base_sepolia",
        token_symbol="USDC",
        expected_recipient=recipient,
        expected_amount_raw=50_000_000,
        latest_block_number=1000,
    )
    assert pending.verified is False and pending.status == "PENDING_CONFIRMATIONS"

    # JSON-RPC client (정상 + 체인 불일치)
    def rpc_handler(request: httpx.Request) -> httpx.Response:
        req = json.loads(request.content.decode("utf-8"))
        m = req["method"]
        if m == "eth_chainId":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": hex(84532)})
        if m == "eth_blockNumber":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": hex(1005)})
        if m == "eth_getTransactionReceipt":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": receipt})
        return httpx.Response(404)

    rpc_client = JsonRpcOnchainClient("https://rpc.base.test", transport=httpx.MockTransport(rpc_handler))
    rpc_ok = rpc_client.verify_tx(
        tx_hash=receipt["transactionHash"],
        chain="base_sepolia",
        token_symbol="USDC",
        expected_recipient=recipient,
        expected_amount_raw=50_000_000,
    )
    assert rpc_ok.verified is True and rpc_ok.confirmations == 6

    wrong_chain = rpc_client.verify_tx(
        tx_hash=receipt["transactionHash"],
        chain="polygon",
        token_symbol="USDC",
        expected_recipient=recipient,
        expected_amount_raw=50_000_000,
    )
    assert wrong_chain.verified is False and "체인 ID 불일치" in wrong_chain.reasons[0]


def test_browser_verifier_jsonld_opengraph_and_httpx_fallback():
    html_jsonld = """
    <html><head>
      <script type="application/ld+json">
        {"@context":"https://schema.org","@type":"Product","name":"소니 WH-1000XM5","gtin13":"4548736132566",
         "sku":"WH-1000XM5","offers":{"@type":"Offer","price":"389000","priceCurrency":"KRW",
         "availability":"https://schema.org/InStock"}}
      </script>
    </head><body><div>무료배송 · 오늘 출발</div></body></html>
    """
    snap = extract_structured_offer_from_html(html_jsonld, page_url="https://shop.kr.test/xm5", market="KR")
    assert snap.title == "소니 WH-1000XM5"
    assert snap.price_amount == "389000" and snap.shipping_amount == "0"
    assert snap.gtin == "4548736132566" and snap.availability == "in_stock"
    cand = snapshot_to_canonical_candidate(snap)
    assert cand.known_subtotal_krw == 389000
    assert cand.availability_status == AvailabilityStatus.AVAILABLE

    html_og = """
    <html><head>
      <meta property="og:title" content="레트로 텀블러 500ml" />
      <meta property="product:price:amount" content="24000" />
      <meta property="product:price:currency" content="KRW" />
    </head><body><p>배송비: 3,000원 / 일시품절</p></body></html>
    """
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, text=html_og))
    fetched = verify_storefront_page(
        "https://mall.kr.test/tumbler",
        market="KR",
        prefer_playwright=True,
        transport=transport,
    )
    assert fetched.title == "레트로 텀블러 500ml"
    assert fetched.price_amount == "24000" and fetched.shipping_amount == "3000"
    assert fetched.availability == "out_of_stock"
    assert fetched.renderer == "httpx_static"


def test_durable_scheduler_recurring_alerts_customs_dead_letter_and_migration_v3():
    with CommerceDatabase(":memory:") as db:
        health = check_database_health(db)
        assert health.schema_version == CURRENT_SCHEMA_VERSION == 3
        assert "scheduled_jobs" in health.table_counts

        sched = DurableCommerceScheduler(db)
        pg = MockPaymentGateway()
        now = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)

        # 1) 반복 구매 + 자동 다음 회차 예약
        plan = sched.order_engine.create_recurring_plan(
            buyer_id="buyer-1",
            product_key="water-2l",
            title="생수 2L x 6병",
            seller="국내마트A",
            interval_days=14,
            max_krw_per_cycle=20000,
        )
        sched.enqueue_job(
            job_type="RECURRING_CYCLE",
            buyer_id="buyer-1",
            target_ref=plan.plan_id,
            run_at=now,
            payload={"current_total_krw": 15900},
        )
        # 2) 가격 알림 스캔
        sched.price_watcher.create_alert(
            buyer_id="buyer-1",
            product_key="wh-1000xm5",
            title="WH-1000XM5",
            target_krw=360000,
        )
        sched.enqueue_job(
            job_type="PRICE_ALERT_SCAN",
            buyer_id="buyer-1",
            target_ref="wh-1000xm5",
            run_at=now,
            payload={"title": "WH-1000XM5", "seller": "국내몰", "observed_krw": 349000, "arrival_days": 2},
        )
        # 3) 통관 서류 보완 + PCCC 갱신 리마인더
        sched.enqueue_job(
            job_type="CUSTOMS_SUPPLEMENT_REMINDER",
            buyer_id="buyer-1",
            target_ref="ord-cb-1",
            run_at=now,
            payload={"pccc_expires_on": "2026-12-20", "supplement_due_date": "2026-12-14"},
        )
        # 4) 알 수 없는 작업 -> 1회 재시도 후 DEAD_LETTER
        bad_job = sched.enqueue_job(
            job_type="UNKNOWN_OP",
            buyer_id="buyer-1",
            target_ref="x",
            run_at=now,
            max_attempts=2,
        )

        tick1 = sched.run_due_jobs(now=now, pg=pg)
        assert tick1.processed_count == 4
        assert tick1.succeeded_count == 3
        assert tick1.retried_count == 1
        rec_res = next(r for r in tick1.results if r.job_type == "RECURRING_CYCLE")
        assert rec_res.next_job_id is not None  # 다음 14일 회차 자동 예약됨!

        # 2분 후 재시도 -> 최대 횟수 도달로 DEAD_LETTER
        tick2 = sched.run_due_jobs(now=now + timedelta(minutes=2), pg=pg)
        assert tick2.dead_letter_count == 1
        assert any(j.job_id == bad_job.job_id and j.status == "DEAD_LETTER" for j in sched.list_jobs())


def test_korean_voice_stt_normalizer():
    raw = "더블유에이치 천 엑스엠 오랑 갤럭시 에스 이십육 이백오십육 기가 사줘"
    res = normalize_korean_voice_transcript(raw)
    assert "WH-1000XM5" in res.normalized_text
    assert "갤럭시 S26" in res.normalized_text
    assert "256GB" in res.normalized_text
    assert set(res.applied_fixes) >= {"WH-1000XM5", "갤럭시 S26", "256GB"}

    water = normalize_korean_voice_transcript("생수 이 리터 여섯 병 두 묶음 2만 원 안에서 사줘")
    assert "2L" in water.normalized_text and "6병" in water.normalized_text


def test_wave8_fastapi_client_mcp_and_cli_integration():
    app = create_app(":memory:")

    code, pii_out = _asgi(app, "POST", "/api/v1/pii/analyze", {"text": "통관 P260123456789 카드 4111-1111-1111-1111"})
    assert code == 200 and "PCCC" in pii_out["detected_types"] and "CARD_NUMBER" in pii_out["detected_types"]

    code, v_out = _asgi(app, "POST", "/api/v1/voice/normalize", {"raw_text": "더블유에이치 천 엑스엠 오"})
    assert code == 200 and v_out["normalized_text"] == "WH-1000XM5"

    code, kms_out = _asgi(app, "POST", "/api/v1/kms/rotation-demo")
    assert code == 200 and kms_out["plaintext_preserved"] is True and kms_out["cross_order_blocked"] is True

    code, html_out = _asgi(
        app,
        "POST",
        "/api/v1/browser/extract-html",
        {
            "html": "<html><head><title>테스트 펜</title></head><body>배송비 3,000원</body></html>",
            "page_url": "https://shop.test/pen",
        },
    )
    assert code == 200 and html_out["shipping_amount"] == "3000"

    spec = STABLECOIN_CONTRACTS[("base_sepolia", "USDC")]
    receipt = _make_erc20_receipt(
        contract=spec.contract_address,
        sender="0x1111111111111111111111111111111111111111",
        recipient="0x2222222222222222222222222222222222222222",
        amount_raw=10_000_000,
    )
    code, oc_out = _asgi(
        app,
        "POST",
        "/api/v1/onchain/verify",
        {
            "receipt": receipt,
            "chain": "base_sepolia",
            "token_symbol": "USDC",
            "expected_recipient": "0x2222222222222222222222222222222222222222",
            "expected_amount_raw": 10_000_000,
            "latest_block_number": 1005,
        },
    )
    assert code == 200 and oc_out["verified"] is True

    code, job_out = _asgi(
        app,
        "POST",
        "/api/v1/scheduler/jobs",
        {
            "job_type": "CUSTOMS_SUPPLEMENT_REMINDER",
            "buyer_id": "buyer-api",
            "target_ref": "ord-1",
            "run_at": "2026-01-01T00:00:00+00:00",
            "payload": {"supplement_due_date": "2026-12-15"},
        },
    )
    assert code == 200 and job_out["status"] == "PENDING"
    code, tick_out = _asgi(app, "POST", "/api/v1/scheduler/run-tick")
    assert code == 200 and tick_out["succeeded_count"] == 1

    # FccApiClient SDK wrapper 검증
    def sdk_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        st, data = _asgi(app, request.method, request.url.path, body)
        return httpx.Response(st, json=data)

    with FccApiClient("http://testserver", transport=httpx.MockTransport(sdk_handler)) as sdk:
        assert sdk.normalize_voice("갤럭시 에스 이십육")["normalized_text"] == "갤럭시 S26"
        assert sdk.kms_rotation_demo()["active_key_id"] == "kms-kek-v2"

    # MCP 2.0 신규 읽기 전용 도구 4종 검증
    ro_mcp = build_mcp_server(enable_execution_tools=False)
    tools = {t.name for t in _run_async(ro_mcp.list_tools())}
    assert {
        "analyze_korean_pii",
        "verify_onchain_erc20_receipt",
        "extract_storefront_offer_html",
        "normalize_korean_voice_transcript",
    } <= tools

    # CLI 신규 서브커맨드 3종 검증
    for argv, expected in (
        (["kms-rotate-demo"], '"active_key_id": "kms-kek-v2"'),
        (["normalize-voice", "더블유에이치 천 엑스엠 오"], '"WH-1000XM5"'),
        (["scheduler-demo"], '"succeeded_count": 1'),
    ):
        buf = io.StringIO()
        with redirect_stdout(buf):
            assert cli_main(argv) == 0
        assert expected in buf.getvalue()
