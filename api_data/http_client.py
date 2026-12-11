"""httpx + tenacity + cachetools 기반의 탄력적 HTTP 클라이언트 및 TTL 캐시 유틸리티."""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from cachetools import TTLCache
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential_jitter

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fcc_commerce.circuit_breaker import DEFAULT_CIRCUIT_BREAKERS, CircuitBreakerRegistry  # noqa: E402

RETRYABLE_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRYABLE_STATUS_CODES
    return False


class ThreadSafeTTLCache:
    """멀티스레드 수집기(ThreadPoolExecutor)에서 안전하게 공유하는 TTL 캐시."""

    def __init__(self, maxsize: int = 512, ttl: float = 3600.0):
        self._lock = threading.RLock()
        self._cache: TTLCache[Any, Any] = TTLCache(maxsize=maxsize, ttl=ttl)

    def get(self, key: Any, default: Any = None) -> Any:
        with self._lock:
            return self._cache.get(key, default)

    def set(self, key: Any, value: Any) -> None:
        with self._lock:
            self._cache[key] = value

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()

    def __contains__(self, key: Any) -> bool:
        with self._lock:
            return key in self._cache


class ResilientHttpClient:
    """연결 풀링(httpx)과 지수 백오프 재시도(tenacity)를 제공하는 공용 HTTP 클라이언트."""

    def __init__(
        self,
        *,
        timeout: float = 12.0,
        user_agent: str = "FCC-catalog/2.0",
        transport: httpx.BaseTransport | None = None,
        circuit_breakers: CircuitBreakerRegistry | None = None,
    ):
        self._breakers = circuit_breakers or DEFAULT_CIRCUIT_BREAKERS
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
            headers={"User-Agent": user_agent, "Accept": "application/json"},
            transport=transport,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential_jitter(initial=0.3, max=2.5),
        retry=retry_if_exception(_is_retryable),
        reraise=True,
    )
    def request_json(
        self,
        url: str,
        *,
        method: str = "GET",
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        host = urlsplit(url).hostname or "unknown"
        self._breakers.allow_request(host)
        verb = method.upper()
        if verb == "GET" and (json_body is not None or data is not None):
            verb = "POST"
        try:
            resp = self._client.request(
                verb,
                url,
                params=params,
                json=json_body,
                data=data,
                headers=headers,
                timeout=timeout,
            )
            resp.raise_for_status()
            self._breakers.record_success(host)
            return resp.json()
        except Exception:
            self._breakers.record_failure(host)
            raise

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential_jitter(initial=0.3, max=2.5),
        retry=retry_if_exception(_is_retryable),
        reraise=True,
    )
    def get_text(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> str:
        host = urlsplit(url).hostname or "unknown"
        self._breakers.allow_request(host)
        try:
            resp = self._client.get(url, params=params, headers=headers, timeout=timeout)
            resp.raise_for_status()
            self._breakers.record_success(host)
            return resp.text
        except Exception:
            self._breakers.record_failure(host)
            raise

    def close(self) -> None:
        self._client.close()


_SHARED_CLIENT: ResilientHttpClient | None = None
_CLIENT_LOCK = threading.Lock()


def shared_http_client() -> ResilientHttpClient:
    global _SHARED_CLIENT
    with _CLIENT_LOCK:
        if _SHARED_CLIENT is None:
            _SHARED_CLIENT = ResilientHttpClient()
        return _SHARED_CLIENT
