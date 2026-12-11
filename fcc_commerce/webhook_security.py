"""결제 알림(Webhook) HMAC-SHA256 서명 및 리플레이 방지 타임스탬프 검증기.

README.md / buyer data/README.md: "검증된 결제 알림으로 결과를 대조한다."
"""

from __future__ import annotations

import hashlib
import hmac
import time


def sign_webhook_payload(secret: str, timestamp: int, raw_body: bytes | str) -> str:
    """`{timestamp}.{raw_body}`에 대한 HMAC-SHA256 16진수 서명을 생성한다."""
    body_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
    message = f"{timestamp}.".encode("ascii") + body_bytes
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_webhook_signature(
    *,
    secret: str,
    timestamp: int,
    signature: str,
    raw_body: bytes | str,
    now_epoch: int | None = None,
    max_age_seconds: int = 300,
) -> tuple[bool, str]:
    """상수 시간 비교(compare_digest)와 리플레이 시간 창(기본 5분)으로 웹훅 서명을 검증한다."""
    if not secret or not signature:
        return False, "웹훅 서명 또는 비밀키가 비어 있습니다."
    now = int(time.time()) if now_epoch is None else now_epoch
    if abs(now - timestamp) > max_age_seconds:
        return False, f"웹훅 타임스탬프 허용 범위({max_age_seconds}초)를 초과했습니다."
    expected = sign_webhook_payload(secret, timestamp, raw_body)
    cleaned_sig = signature.strip().removeprefix("sha256=").lower()
    if not hmac.compare_digest(expected, cleaned_sig):
        return False, "웹훅 HMAC 서명이 일치하지 않습니다."
    return True, "서명 검증 완료"
