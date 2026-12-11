"""PayPal Checkout v2 샌드박스/운영 REST API 어댑터.

DATA_SOURCES.md(해외 PG):
- OAuth2 토큰 발급 → 주문 생성(PayPal-Request-Id 멱등성) → 구매자 승인 → 수납(capture) → 환불(refund)
- httpx.BaseTransport 주입을 지원해 네트워크/계정 없이 전체 흐름을 결정적으로 검증한다.
"""

from __future__ import annotations

import base64
import os
from decimal import Decimal
from typing import Any

import httpx
from pydantic import BaseModel

SANDBOX_BASE_URL = "https://api-m.sandbox.paypal.com"
LIVE_BASE_URL = "https://api-m.paypal.com"


class PayPalOrderSummary(BaseModel):
    paypal_order_id: str
    status: str
    approve_url: str | None = None
    capture_id: str | None = None
    amount: str | None = None
    currency: str | None = None


class PayPalRefundSummary(BaseModel):
    refund_id: str
    status: str
    amount: str | None = None
    currency: str | None = None


class PayPalCheckoutAdapter:
    """PayPal Checkout v2 클라이언트 (기본값은 샌드박스 엔드포인트)."""

    provider_name = "paypal_checkout_v2"

    def __init__(
        self,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
        sandbox: bool = True,
        transport: httpx.BaseTransport | None = None,
    ):
        self._client_id = client_id or os.getenv("PAYPAL_CLIENT_ID", "")
        self._client_secret = client_secret or os.getenv("PAYPAL_CLIENT_SECRET", "")
        self._base_url = SANDBOX_BASE_URL if sandbox else LIVE_BASE_URL
        self._transport = transport
        self._access_token: str | None = None

    def _make_client(self) -> httpx.Client:
        return httpx.Client(base_url=self._base_url, timeout=15.0, transport=self._transport)

    def _get_token(self, client: httpx.Client) -> str:
        if self._access_token:
            return self._access_token
        if not self._client_id or not self._client_secret:
            raise ValueError("PAYPAL_CLIENT_ID와 PAYPAL_CLIENT_SECRET이 필요합니다.")
        creds = base64.b64encode(f"{self._client_id}:{self._client_secret}".encode()).decode("ascii")
        resp = client.post(
            "/v1/oauth2/token",
            headers={"Authorization": f"Basic {creds}", "Content-Type": "application/x-www-form-urlencoded"},
            data={"grant_type": "client_credentials"},
        )
        resp.raise_for_status()
        self._access_token = str(resp.json()["access_token"])
        return self._access_token

    def create_order(
        self,
        *,
        amount: Decimal | str,
        currency: str,
        idempotency_key: str,
        reference_id: str,
    ) -> PayPalOrderSummary:
        with self._make_client() as client:
            token = self._get_token(client)
            resp = client.post(
                "/v2/checkout/orders",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "PayPal-Request-Id": idempotency_key,
                },
                json={
                    "intent": "CAPTURE",
                    "purchase_units": [
                        {
                            "reference_id": reference_id,
                            "amount": {"currency_code": currency.upper(), "value": f"{Decimal(str(amount)):.2f}"},
                        }
                    ],
                },
            )
            resp.raise_for_status()
            data: dict[str, Any] = resp.json()
        approve = next((lnk["href"] for lnk in data.get("links", []) if lnk.get("rel") == "approve"), None)
        return PayPalOrderSummary(
            paypal_order_id=str(data["id"]),
            status=str(data["status"]),
            approve_url=approve,
            amount=f"{Decimal(str(amount)):.2f}",
            currency=currency.upper(),
        )

    def capture_order(self, *, paypal_order_id: str, idempotency_key: str) -> PayPalOrderSummary:
        with self._make_client() as client:
            token = self._get_token(client)
            resp = client.post(
                f"/v2/checkout/orders/{paypal_order_id}/capture",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "PayPal-Request-Id": idempotency_key,
                },
                json={},
            )
            resp.raise_for_status()
            data: dict[str, Any] = resp.json()
        capture_id: str | None = None
        amount: str | None = None
        currency: str | None = None
        units = data.get("purchase_units") or []
        if units:
            captures = units[0].get("payments", {}).get("captures") or []
            if captures:
                capture_id = str(captures[0].get("id") or "")
                amt_obj = captures[0].get("amount") or {}
                amount = amt_obj.get("value")
                currency = amt_obj.get("currency_code")
        return PayPalOrderSummary(
            paypal_order_id=str(data["id"]),
            status=str(data["status"]),
            capture_id=capture_id,
            amount=amount,
            currency=currency,
        )

    def refund_capture(
        self,
        *,
        capture_id: str,
        idempotency_key: str,
        amount: Decimal | str | None = None,
        currency: str | None = None,
        note: str = "FCC order refund",
    ) -> PayPalRefundSummary:
        body: dict[str, Any] = {"note_to_payer": note}
        if amount is not None and currency is not None:
            body["amount"] = {"value": f"{Decimal(str(amount)):.2f}", "currency_code": currency.upper()}
        with self._make_client() as client:
            token = self._get_token(client)
            resp = client.post(
                f"/v2/payments/captures/{capture_id}/refund",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "PayPal-Request-Id": idempotency_key,
                },
                json=body,
            )
            resp.raise_for_status()
            data: dict[str, Any] = resp.json()
        amt_obj = data.get("amount") or {}
        return PayPalRefundSummary(
            refund_id=str(data["id"]),
            status=str(data["status"]),
            amount=amt_obj.get("value"),
            currency=amt_obj.get("currency_code"),
        )
