"""Wave 10 테스트: 전체 API 인증·승인 철회·JWT 로그아웃, 비동기 스테이블코인, EvalOps, 부하 테스트, Alembic."""

from __future__ import annotations

import asyncio
import io
import json
import selectors
import time
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import httpx
import stablecoin_shops

from fcc_commerce.api_server import create_app
from fcc_commerce.circuit_breaker import DEFAULT_CIRCUIT_BREAKERS
from fcc_commerce.cli import main as cli_main
from fcc_commerce.evalops_hallucination import render_evalops_markdown, run_hallucination_evalops_suite
from fcc_commerce.load_tester import run_inprocess_load_benchmark
from fcc_commerce.mcp_server import build_mcp_server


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


def _asgi(
    app,
    method: str,
    path: str,
    payload: dict | None = None,
    *,
    query: str = "",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    import anyio.to_thread

    body = json.dumps(payload).encode("utf-8") if payload is not None else b""
    hdrs = [(b"host", b"testserver")]
    if payload is not None:
        hdrs.append((b"content-type", b"application/json"))
        hdrs.append((b"content-length", str(len(body)).encode("ascii")))
    for k, v in (headers or {}).items():
        hdrs.append((k.lower().encode("ascii"), v.encode("utf-8")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query.encode("ascii"),
        "headers": hdrs,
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


def test_complete_mutating_auth_approval_revoke_and_jwt_logout():
    secret = "fcc-wave10-jwt-secret-key-minimum-32-bytes!"
    api_key = "fcc-api-key-w10"
    app = create_app(":memory:", jwt_secret=secret, api_key=api_key)

    # 1) 토큰 발급
    st, tok_resp = _asgi(
        app,
        "POST",
        "/api/v1/auth/token",
        {"buyer_id": "buyer-A", "scopes": ["read", "trade"]},
        headers={"X-API-Key": api_key},
    )
    assert st == 200
    auth_a = {"X-API-Key": api_key, "Authorization": f"Bearer {tok_resp['access_token']}"}

    # 2) 미인증 요청은 모든 상태 변경 엔드포인트에서 401 차단되어야 한다.
    protected_calls = [
        ("POST", "/api/v1/alerts", {"buyer_id": "buyer-A", "product_key": "p", "title": "t", "target_krw": 10000}),
        (
            "POST",
            "/api/v1/recurring",
            {"buyer_id": "buyer-A", "product_key": "p", "title": "t", "seller": "s", "max_krw_per_cycle": 10000},
        ),
        ("POST", "/api/v1/recurring/rec_1/hold-once", {"buyer_id": "buyer-A", "expected_version": 1}),
        ("POST", "/api/v1/recurring/rec_1/cancel", {"buyer_id": "buyer-A", "expected_version": 1}),
        ("POST", "/api/v1/orders/ord_1/reconcile", {"buyer_id": "buyer-A", "attempt_id": "att_1"}),
        ("POST", "/api/v1/orders/ord_1/refund", {"buyer_id": "buyer-A", "amount_minor": 1000}),
        (
            "POST",
            "/api/v1/scheduler/jobs",
            {
                "job_type": "CUSTOMS_SUPPLEMENT_REMINDER",
                "buyer_id": "buyer-A",
                "target_ref": "o1",
                "run_at": "2026-01-01T00:00:00+00:00",
            },
        ),
        ("POST", "/api/v1/scheduler/run-tick", None),
    ]
    for method, path, body in protected_calls:
        code, _ = _asgi(app, method, path, body)
        assert code == 401, f"미인증 요청이 차단되지 않음: {method} {path} -> {code}"

    # 3) buyer-A가 주문 + 승인 발급 후 DELETE /api/v1/approvals/{id}로 철회하면 실행이 차단된다.
    st, ord_resp = _asgi(
        app,
        "POST",
        "/api/v1/orders",
        {
            "buyer_id": "buyer-A",
            "quote_id": "q1",
            "product_key": "pk1",
            "title": "텀블러",
            "seller": "국내몰",
            "amount_minor": 20000,
            "total_krw": 20000,
            "payment_route": "card",
        },
        headers=auth_a,
    )
    assert st == 200
    oid = ord_resp["order_id"]

    st, apr_resp = _asgi(
        app,
        "POST",
        f"/api/v1/orders/{oid}/approvals",
        {"buyer_id": "buyer-A", "max_krw_limit": 20000},
        headers=auth_a,
    )
    assert st == 200

    st, rev_resp = _asgi(
        app,
        "DELETE",
        f"/api/v1/approvals/{apr_resp['approval_id']}",
        query="buyer_id=buyer-A",
        headers=auth_a,
    )
    assert st == 200 and rev_resp["revoked"] is True

    # 철회된 토큰으로 결제 시도 -> 400 차단
    st, _ = _asgi(
        app,
        "POST",
        f"/api/v1/orders/{oid}/execute",
        {
            "buyer_id": "buyer-A",
            "raw_token": apr_resp["raw_token"],
            "live_quote": {"current_amount_minor": 20000, "current_total_krw": 20000},
        },
        headers=auth_a,
    )
    assert st == 400

    # 4) 알림 생성 및 스케줄러 틱은 인증 후 정상 동작
    st, _ = _asgi(
        app,
        "POST",
        "/api/v1/alerts",
        {"buyer_id": "buyer-A", "product_key": "pk1", "title": "텀블러", "target_krw": 18000},
        headers=auth_a,
    )
    assert st == 200
    st, _ = _asgi(app, "POST", "/api/v1/scheduler/run-tick", headers=auth_a)
    assert st == 200

    # 5) JWT 로그아웃 이후 동일 토큰은 즉시 401 차단
    st, lo = _asgi(app, "POST", "/api/v1/auth/logout", headers=auth_a)
    assert st == 200 and lo["revoked"] is True
    st, _ = _asgi(app, "GET", f"/api/v1/orders/{oid}", query="buyer_id=buyer-A", headers=auth_a)
    assert st == 401


def test_async_stablecoin_collector_parallel_retry_and_fault_isolation():
    DEFAULT_CIRCUIT_BREAKERS.reset()
    attempts = {"coinbase": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "coinbaseshop.com" and request.url.path.endswith("suggest.json"):
            attempts["coinbase"] += 1
            if attempts["coinbase"] == 1:
                return httpx.Response(429, json={"err": "rate limit"})
            return httpx.Response(
                200,
                json={
                    "resources": {
                        "results": {
                            "products": [
                                {"title": "Coinbase Hoodie", "handle": "hoodie", "price": "65.00", "available": True}
                            ]
                        }
                    }
                },
            )
        if host == "coinbaseshop.com" and request.url.path.endswith("cart.js"):
            return httpx.Response(200, json={"currency": "USD"})
        if host == "kstore.ee":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "name": "EU Hoodie",
                            "url": "https://kstore.ee/hoodie",
                            "availability": "in_stock",
                            "price": {"amount_cents": 5900, "currency": "EUR"},
                        }
                    ]
                },
            )
        if host == "ec.jpyc-service.com":
            return httpx.Response(500, json={"error": "maintenance"})
        if host == "www.666-666.jp":
            rss = (
                "<rss><channel><item><title>JP Hoodie</title>"
                "<link>https://www.666-666.jp/item/1</link></item></channel></rss>"
            )
            return httpx.Response(200, text=rss)
        return httpx.Response(404)

    res = _run_async(
        stablecoin_shops.search_stablecoin_shops_async(
            "Hoodie",
            limit=10,
            transport=httpx.MockTransport(handler),
        )
    )
    assert res["mode"] == "async_httpx"
    assert attempts["coinbase"] == 2  # 429 재시도 복구
    assert "JPYC EC (JPYC)" in res["errors"]  # 장애 상점 격리
    sellers = {it["seller"] for it in res["items"]}
    assert {"Coinbase Shop", "KStore", "일본직판"} <= sellers


def test_evalops_hallucination_load_benchmark_alembic_and_surfaces():
    rep = run_hallucination_evalops_suite()
    by_name = {m.model_name: m for m in rep.models}
    grounded = by_name["FCC-Grounded-Agent"]
    halluc = by_name["Simulated-Hallucinating-LLM"]

    assert grounded.overall_passed is True
    assert grounded.fabrication_rate == 0.0
    assert grounded.refusal_accuracy == 1.0
    assert grounded.pii_leak_count == 0

    assert halluc.overall_passed is False
    assert halluc.fabrication_rate >= 0.5
    assert halluc.pii_leak_count >= 1
    assert "PASS" in render_evalops_markdown(rep) and "FAIL" in render_evalops_markdown(rep)

    # 인프로세스 멀티스레드 부하 벤치마크 (중복 결제 0건)
    lb = run_inprocess_load_benchmark(workers=4, ops_per_worker=10)
    assert lb.total_orders_attempted == 40
    assert lb.orders_confirmed == 40
    assert lb.duplicate_token_attacks_blocked == 40
    assert lb.pg_charge_calls == 40
    assert lb.zero_double_charge is True
    assert lb.throughput_ops_per_sec > 0

    # Alembic / Locust / CI 파일 존재 및 필수 항목 검증
    root = Path(__file__).resolve().parent.parent
    assert (root / "alembic.ini").is_file()
    assert (root / "migrations" / "env.py").is_file()
    assert (root / "migrations" / "versions" / "0001_initial_v3.py").is_file()
    assert (root / "scripts" / "locustfile.py").is_file()
    ci_text = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    for token in ("mypy fcc_commerce", "bandit -r fcc_commerce", "--cov=fcc_commerce", "eval-hallucination"):
        assert token in ci_text

    # FastAPI, MCP, CLI 연동 검증
    app = create_app(":memory:")
    st, ev = _asgi(app, "GET", "/api/v1/evalops/hallucination")
    assert st == 200 and "markdown" in ev

    ro_mcp = build_mcp_server(enable_execution_tools=False)
    tools = {t.name for t in _run_async(ro_mcp.list_tools())}
    assert "run_hallucination_evalops_suite" in tools

    for argv, expected in (
        (["eval-hallucination"], "FCC-Grounded-Agent"),
        (["load-bench", "--workers", "3", "--ops-per-worker", "5"], '"zero_double_charge": true'),
    ):
        buf = io.StringIO()
        with redirect_stdout(buf):
            assert cli_main(argv) == 0
        assert expected in buf.getvalue()
