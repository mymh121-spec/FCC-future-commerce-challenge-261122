"""Locust HTTP 부하 테스트 시나리오 (실행: locust -f scripts/locustfile.py --host=http://127.0.0.1:8000)."""

from __future__ import annotations

from locust import HttpUser, between, task


class FccCommerceUser(HttpUser):
    wait_time = between(0.2, 1.0)

    @task(3)
    def parse_korean_request(self) -> None:
        self.client.post(
            "/api/v1/parse-request",
            json={"text": "생수 두 묶음을 금요일까지 2만 원 안에서 포인트 아끼고 사줘"},
        )

    @task(2)
    def hybrid_semantic_search(self) -> None:
        self.client.post(
            "/api/v1/search/hybrid",
            json={
                "query": "노캔 무선 헤드폰",
                "catalog": [
                    {"item_id": "1", "title": "Sony WH-1000XM5 Bluetooth ANC Headset", "market": "US"},
                    {"item_id": "2", "title": "LAMY Safari Fountain Pen", "market": "DE"},
                ],
                "top_k": 5,
            },
        )

    @task(2)
    def kr_shipping_estimate(self) -> None:
        self.client.post("/api/v1/shipping/kr-estimate", json={"postal_code": "63000"})

    @task(1)
    def health_and_metrics(self) -> None:
        self.client.get("/health")
        self.client.get("/metrics")
