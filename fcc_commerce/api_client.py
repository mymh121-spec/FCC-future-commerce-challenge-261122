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
    ):
        self.base_url = base_url.rstrip("/")
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout),
            transport=transport,
        )

    def close(self) -> None:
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
