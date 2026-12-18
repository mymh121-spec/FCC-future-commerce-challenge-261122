"""FCC FastAPI REST 백엔드용 타입 안전 HTTP 클라이언트 SDK.

UI(Streamlit)나 외부 파이썬 앱에서 서버 경계(api_server.py)를 호출할 때 사용한다.
"""

from __future__ import annotations

from typing import Any

import httpx


class FccApiClient:
    """FastAPI REST 서버와 통신하는 동기 httpx 클라이언트."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        *,
        timeout: float = 10.0,
        transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self._owns_client = client is None
        self._client = (
            client
            if client is not None
            else httpx.Client(
                base_url=self.base_url,
                timeout=httpx.Timeout(timeout),
                transport=transport,
            )
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> FccApiClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def health(self) -> dict[str, Any]:
        resp = self._client.get("/health")
        resp.raise_for_status()
        return resp.json()

    def is_available(self) -> bool:
        try:
            data = self.health()
            return data.get("status") == "ok"
        except Exception:
            return False

    def parse_request(self, text: str) -> dict[str, Any]:
        resp = self._client.post("/api/v1/parse-request", json={"text": text})
        resp.raise_for_status()
        return resp.json()

    def verify_all(self) -> dict[str, Any]:
        resp = self._client.get("/api/v1/verify-all")
        resp.raise_for_status()
        return resp.json()

    def framing_bias_benchmark(self) -> dict[str, Any]:
        resp = self._client.get("/api/v1/benchmark/framing-bias")
        resp.raise_for_status()
        return resp.json()

    def multi_model_bias_benchmark(self) -> dict[str, Any]:
        resp = self._client.get("/api/v1/benchmark/multi-model")
        resp.raise_for_status()
        return resp.json()

    def create_alert(
        self,
        *,
        buyer_id: str,
        product_key: str,
        title: str,
        target_krw: int,
        max_arrival_days: int | None = None,
    ) -> dict[str, Any]:
        resp = self._client.post(
            "/api/v1/alerts",
            json={
                "buyer_id": buyer_id,
                "product_key": product_key,
                "title": title,
                "target_krw": target_krw,
                "max_arrival_days": max_arrival_days,
            },
        )
        resp.raise_for_status()
        return resp.json()

    def record_observation(
        self,
        *,
        product_key: str,
        title: str,
        seller: str,
        total_krw: int,
        market: str = "KR",
        arrival_days: int | None = None,
    ) -> dict[str, Any]:
        resp = self._client.post(
            "/api/v1/observations",
            json={
                "product_key": product_key,
                "title": title,
                "seller": seller,
                "total_krw": total_krw,
                "market": market,
                "arrival_days": arrival_days,
            },
        )
        resp.raise_for_status()
        return resp.json()

    def price_history(self, product_key: str) -> dict[str, Any]:
        resp = self._client.get(f"/api/v1/price-history/{product_key}")
        resp.raise_for_status()
        return resp.json()

    def match_products(self, candidates: list[dict[str, Any]]) -> dict[str, Any]:
        resp = self._client.post("/api/v1/products/match", json={"candidates": candidates})
        resp.raise_for_status()
        return resp.json()

    def redact_pii(self, text: str) -> dict[str, Any]:
        resp = self._client.post("/api/v1/pii/redact", json={"text": text})
        resp.raise_for_status()
        return resp.json()

    def analyze_pii(self, text: str, *, strict_luhn: bool = True) -> dict[str, Any]:
        resp = self._client.post("/api/v1/pii/analyze", json={"text": text, "strict_luhn": strict_luhn})
        resp.raise_for_status()
        return resp.json()

    def normalize_voice(self, raw_text: str) -> dict[str, Any]:
        resp = self._client.post("/api/v1/voice/normalize", json={"raw_text": raw_text})
        resp.raise_for_status()
        return resp.json()

    def extract_storefront_html(
        self,
        *,
        html: str,
        page_url: str,
        market: str = "KR",
        seller: str | None = None,
    ) -> dict[str, Any]:
        resp = self._client.post(
            "/api/v1/browser/extract-html",
            json={"html": html, "page_url": page_url, "market": market, "seller": seller},
        )
        resp.raise_for_status()
        return resp.json()

    def verify_onchain(self, payload: dict[str, Any]) -> dict[str, Any]:
        resp = self._client.post("/api/v1/onchain/verify", json=payload)
        resp.raise_for_status()
        return resp.json()

    def kms_rotation_demo(self) -> dict[str, Any]:
        resp = self._client.post("/api/v1/kms/rotation-demo")
        resp.raise_for_status()
        return resp.json()

    def scheduler_run_tick(self) -> dict[str, Any]:
        resp = self._client.post("/api/v1/scheduler/run-tick")
        resp.raise_for_status()
        return resp.json()

    def revoke_approval(
        self,
        *,
        approval_id: str,
        buyer_id: str,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        resp = self._client.delete(
            f"/api/v1/approvals/{approval_id}",
            params={"buyer_id": buyer_id},
            headers=headers,
        )
        resp.raise_for_status()
        return resp.json()

    def logout(self, *, headers: dict[str, str] | None = None) -> dict[str, Any]:
        resp = self._client.post("/api/v1/auth/logout", headers=headers)
        resp.raise_for_status()
        return resp.json()

    # ---- 통합 E2E 구매 플로우 & 가상 결제 디버깅 SDK ----

    def flow_search(
        self,
        query: str,
        *,
        market: str = "ALL",
        limit: int = 10,
        use_live_search: bool = False,
    ) -> dict[str, Any]:
        resp = self._client.post(
            "/api/v1/flow/search",
            json={"query": query, "market": market, "limit": limit, "use_live_search": use_live_search},
        )
        resp.raise_for_status()
        return resp.json()

    def flow_quote(self, payload: dict[str, Any]) -> dict[str, Any]:
        resp = self._client.post("/api/v1/flow/quote", json=payload)
        resp.raise_for_status()
        return resp.json()

    def create_order(
        self,
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        resp = self._client.post("/api/v1/orders", json=payload, headers=headers)
        resp.raise_for_status()
        return resp.json()

    def list_orders(
        self,
        buyer_id: str,
        *,
        status: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"buyer_id": buyer_id}
        if status:
            params["status"] = status
        resp = self._client.get("/api/v1/orders", params=params, headers=headers)
        resp.raise_for_status()
        return resp.json()

    def get_order_detail(
        self,
        order_id: str,
        *,
        buyer_id: str,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        resp = self._client.get(
            f"/api/v1/orders/{order_id}/detail",
            params={"buyer_id": buyer_id},
            headers=headers,
        )
        resp.raise_for_status()
        return resp.json()

    def issue_approval(
        self,
        order_id: str,
        *,
        buyer_id: str,
        max_krw_limit: int,
        max_points_limit: int = 0,
        ttl_seconds: int = 300,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        resp = self._client.post(
            f"/api/v1/orders/{order_id}/approvals",
            json={
                "buyer_id": buyer_id,
                "max_krw_limit": max_krw_limit,
                "max_points_limit": max_points_limit,
                "ttl_seconds": ttl_seconds,
            },
            headers=headers,
        )
        resp.raise_for_status()
        return resp.json()

    def execute_payment(
        self,
        order_id: str,
        *,
        buyer_id: str,
        raw_token: str,
        live_quote: dict[str, Any],
        pg_behavior: str = "approve",
        stablecoin_chain: str | None = None,
        simulate_post_payment_order_failure: bool = False,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        resp = self._client.post(
            f"/api/v1/orders/{order_id}/execute",
            json={
                "buyer_id": buyer_id,
                "raw_token": raw_token,
                "live_quote": live_quote,
                "pg_behavior": pg_behavior,
                "stablecoin_chain": stablecoin_chain,
                "simulate_post_payment_order_failure": simulate_post_payment_order_failure,
            },
            headers=headers,
        )
        resp.raise_for_status()
        return resp.json()

    def reconcile_payment(
        self,
        order_id: str,
        *,
        buyer_id: str,
        attempt_id: str | None = None,
        advance_blocks: int = 0,
        chain: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        resp = self._client.post(
            f"/api/v1/orders/{order_id}/reconcile",
            json={
                "buyer_id": buyer_id,
                "attempt_id": attempt_id,
                "advance_blocks": advance_blocks,
                "chain": chain,
            },
            headers=headers,
        )
        resp.raise_for_status()
        return resp.json()

    def complete_additional_auth(
        self,
        order_id: str,
        *,
        buyer_id: str,
        attempt_id: str | None = None,
        approve: bool = True,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        resp = self._client.post(
            f"/api/v1/orders/{order_id}/complete-auth",
            json={"buyer_id": buyer_id, "attempt_id": attempt_id, "approve": approve},
            headers=headers,
        )
        resp.raise_for_status()
        return resp.json()

    def cancel_order(
        self,
        order_id: str,
        *,
        buyer_id: str,
        reason: str = "사용자 요청 취소",
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        resp = self._client.post(
            f"/api/v1/orders/{order_id}/cancel",
            json={"buyer_id": buyer_id, "reason": reason},
            headers=headers,
        )
        resp.raise_for_status()
        return resp.json()

    def refund_order(
        self,
        order_id: str,
        *,
        buyer_id: str,
        amount_minor: int | None = None,
        reason: str = "구매자 요청 환불",
        idempotency_key: str | None = None,
        pg_refund_behavior: str = "succeed",
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        resp = self._client.post(
            f"/api/v1/orders/{order_id}/refund",
            json={
                "buyer_id": buyer_id,
                "amount_minor": amount_minor,
                "reason": reason,
                "idempotency_key": idempotency_key,
                "pg_refund_behavior": pg_refund_behavior,
            },
            headers=headers,
        )
        resp.raise_for_status()
        return resp.json()

    def pg_debug_trace(self, *, order_id: str | None = None) -> dict[str, Any]:
        params = {"order_id": order_id} if order_id else {}
        resp = self._client.get("/api/v1/debug/pg-trace", params=params)
        resp.raise_for_status()
        return resp.json()

    def advance_onchain_blocks(self, chain: str = "base_sepolia", blocks: int = 5) -> dict[str, Any]:
        resp = self._client.post(
            "/api/v1/debug/onchain/advance-blocks",
            json={"chain": chain, "blocks": blocks},
        )
        resp.raise_for_status()
        return resp.json()

    def onchain_debug_receipts(
        self,
        *,
        order_id: str | None = None,
        tx_hash: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, str] = {}
        if order_id:
            params["order_id"] = order_id
        if tx_hash:
            params["tx_hash"] = tx_hash
        resp = self._client.get("/api/v1/debug/onchain/receipts", params=params)
        resp.raise_for_status()
        return resp.json()

    def settlement_summary(self) -> dict[str, Any]:
        resp = self._client.get("/api/v1/settlement/summary")
        resp.raise_for_status()
        return resp.json()
