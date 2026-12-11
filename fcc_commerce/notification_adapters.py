"""목표가 알림·통관 보완 리마인더·주문 확정 이벤트용 외부 알림 채널 어댑터 (Slack·Telegram·Discord).

- 외부 메신저 웹훅 전송 전 `analyze_pii_entities`로 PCCC·카드번호·연락처·도로명주소를 자동 마스킹한다.
- httpx + tenacity 재시도와 `transport` 주입을 지원해 네트워크 없이도 결정적으로 테스트할 수 있다.
"""

from __future__ import annotations

from typing import Protocol

import httpx
from pydantic import BaseModel, Field
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from fcc_commerce.pii_guard import analyze_pii_entities


class NotificationMessage(BaseModel):
    category: str  # price_alert | customs_reminder | order_confirmed | recurring_executed
    title: str
    body: str
    buyer_id: str | None = None
    severity: str = "info"  # info | warning | critical


class NotificationDeliveryResult(BaseModel):
    channel: str
    delivered: bool
    status_code: int | None = None
    redacted_pii_types: list[str] = Field(default_factory=list)
    error: str | None = None


class NotificationChannel(Protocol):
    channel_name: str

    def send(self, message: NotificationMessage) -> NotificationDeliveryResult: ...


def _sanitize_message(msg: NotificationMessage) -> tuple[str, str, list[str]]:
    r_title = analyze_pii_entities(msg.title)
    r_body = analyze_pii_entities(msg.body)
    types = list(dict.fromkeys([*r_title.detected_types, *r_body.detected_types]))
    return r_title.redacted_text, r_body.redacted_text, types


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=0.05, max=0.4),
    retry=retry_if_exception_type((httpx.TransportError, httpx.HTTPStatusError)),
    reraise=True,
)
def _post_json(url: str, payload: dict, *, timeout: float, transport: httpx.BaseTransport | None) -> int:
    with httpx.Client(timeout=timeout, transport=transport) as client:
        resp = client.post(url, json=payload)
        if resp.status_code >= 500 or resp.status_code == 429:
            resp.raise_for_status()
        if resp.status_code >= 400:
            raise RuntimeError(f"알림 채널 오류 HTTP {resp.status_code}: {resp.text[:160]}")
        return resp.status_code


class SlackWebhookNotifier:
    channel_name = "slack"

    def __init__(self, webhook_url: str, *, timeout: float = 5.0, transport: httpx.BaseTransport | None = None):
        self._url = webhook_url
        self._timeout = timeout
        self._transport = transport

    def send(self, message: NotificationMessage) -> NotificationDeliveryResult:
        title, body, pii_types = _sanitize_message(message)
        payload = {"text": f"*[{message.category.upper()}] {title}*\n{body}"}
        try:
            code = _post_json(self._url, payload, timeout=self._timeout, transport=self._transport)
            return NotificationDeliveryResult(
                channel=self.channel_name,
                delivered=True,
                status_code=code,
                redacted_pii_types=pii_types,
            )
        except Exception as exc:
            return NotificationDeliveryResult(
                channel=self.channel_name,
                delivered=False,
                redacted_pii_types=pii_types,
                error=str(exc),
            )


class TelegramBotNotifier:
    channel_name = "telegram"

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        *,
        timeout: float = 5.0,
        transport: httpx.BaseTransport | None = None,
    ):
        self._url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        self._chat_id = chat_id
        self._timeout = timeout
        self._transport = transport

    def send(self, message: NotificationMessage) -> NotificationDeliveryResult:
        title, body, pii_types = _sanitize_message(message)
        payload = {
            "chat_id": self._chat_id,
            "text": f"[{message.category.upper()}] {title}\n{body}",
            "disable_web_page_preview": True,
        }
        try:
            code = _post_json(self._url, payload, timeout=self._timeout, transport=self._transport)
            return NotificationDeliveryResult(
                channel=self.channel_name,
                delivered=True,
                status_code=code,
                redacted_pii_types=pii_types,
            )
        except Exception as exc:
            return NotificationDeliveryResult(
                channel=self.channel_name,
                delivered=False,
                redacted_pii_types=pii_types,
                error=str(exc),
            )


class DiscordWebhookNotifier:
    channel_name = "discord"

    def __init__(self, webhook_url: str, *, timeout: float = 5.0, transport: httpx.BaseTransport | None = None):
        self._url = webhook_url
        self._timeout = timeout
        self._transport = transport

    def send(self, message: NotificationMessage) -> NotificationDeliveryResult:
        title, body, pii_types = _sanitize_message(message)
        payload = {"content": f"**[{message.category.upper()}] {title}**\n{body}"}
        try:
            code = _post_json(self._url, payload, timeout=self._timeout, transport=self._transport)
            return NotificationDeliveryResult(
                channel=self.channel_name,
                delivered=True,
                status_code=code,
                redacted_pii_types=pii_types,
            )
        except Exception as exc:
            return NotificationDeliveryResult(
                channel=self.channel_name,
                delivered=False,
                redacted_pii_types=pii_types,
                error=str(exc),
            )


class NotificationDispatcher:
    """여러 알림 채널로 팬아웃 발송하되 일부 채널 실패가 다른 채널을 막지 않도록 격리한다."""

    def __init__(self, channels: list[NotificationChannel] | None = None):
        self._channels: list[NotificationChannel] = list(channels or [])

    def register(self, channel: NotificationChannel) -> None:
        self._channels.append(channel)

    def dispatch(self, message: NotificationMessage) -> list[NotificationDeliveryResult]:
        return [ch.send(message) for ch in self._channels]
