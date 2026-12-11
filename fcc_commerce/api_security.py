"""FastAPI 보안 경계: PyJWT(HS256) 구매자 인증, 토큰 버킷 속도 제한(Rate Limit), 환경변수 런타임 설정."""

from __future__ import annotations

import hmac
import os
import threading
import time
from pathlib import Path
from uuid import uuid4

import jwt
from pydantic import BaseModel, Field


class JwtClaims(BaseModel):
    sub: str
    jti: str = ""
    scopes: list[str] = Field(default_factory=list)
    iss: str = "fcc-commerce"
    iat: int
    exp: int


class JwtRevocationStore:
    """로그아웃·침해 대응 시 폐기된 JWT(jti)를 만료 시각까지 스레드 안전하게 차단한다."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._revoked: dict[str, int] = {}

    def revoke(self, jti: str, exp: int) -> None:
        if not jti:
            return
        now = int(time.time())
        with self._lock:
            self._prune_locked(now)
            self._revoked[jti] = max(exp, now)

    def is_revoked(self, jti: str) -> bool:
        if not jti:
            return False
        now = int(time.time())
        with self._lock:
            self._prune_locked(now)
            return jti in self._revoked

    def _prune_locked(self, now: int) -> None:
        expired = [k for k, exp_ts in self._revoked.items() if exp_ts < now]
        for k in expired:
            del self._revoked[k]

    def count(self) -> int:
        with self._lock:
            self._prune_locked(int(time.time()))
            return len(self._revoked)


def issue_buyer_jwt(
    buyer_id: str,
    *,
    secret: str,
    scopes: tuple[str, ...] = ("read", "trade"),
    ttl_seconds: int = 3600,
    now_ts: int | None = None,
) -> str:
    """구매자 소유권(sub)과 권한 스코프(read/trade)가 바인딩된 HS256 JWT를 발급한다."""
    if not buyer_id.strip():
        raise ValueError("buyer_id는 비어 있을 수 없습니다.")
    if len(secret.encode("utf-8")) < 32:
        raise ValueError("HS256 JWT 비밀키는 RFC 7518 기준 최소 32바이트 이상이어야 합니다.")
    iat = int(time.time()) if now_ts is None else int(now_ts)
    exp = iat + max(1, ttl_seconds)
    payload = {
        "sub": buyer_id,
        "jti": f"jti_{uuid4().hex[:16]}",
        "scopes": list(scopes),
        "iss": "fcc-commerce",
        "iat": iat,
        "exp": exp,
    }
    token = jwt.encode(payload, secret, algorithm="HS256")
    return token if isinstance(token, str) else token.decode("ascii")


def verify_buyer_jwt(
    token: str,
    *,
    secret: str,
    required_scope: str | None = None,
    expected_buyer_id: str | None = None,
    revocation_store: JwtRevocationStore | None = None,
) -> JwtClaims:
    """HS256 JWT 서명·만료·폐기 여부·발급자·권한 스코프·구매자 일치 여부를 검증한다."""
    try:
        decoded = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            issuer="fcc-commerce",
            options={"require": ["sub", "exp", "iat", "iss"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise PermissionError("만료된 인증 토큰입니다.") from exc
    except jwt.PyJWTError as exc:
        raise PermissionError(f"유효하지 않은 인증 토큰입니다: {exc}") from exc

    claims = JwtClaims(
        sub=str(decoded["sub"]),
        jti=str(decoded.get("jti") or ""),
        scopes=[str(s) for s in decoded.get("scopes", [])],
        iss=str(decoded["iss"]),
        iat=int(decoded["iat"]),
        exp=int(decoded["exp"]),
    )
    if revocation_store is not None and revocation_store.is_revoked(claims.jti):
        raise PermissionError("로그아웃되었거나 폐기된 인증 토큰입니다.")
    if required_scope and required_scope not in claims.scopes:
        raise PermissionError(f"필요한 권한 스코프({required_scope})가 토큰에 없습니다.")
    if expected_buyer_id is not None and claims.sub != expected_buyer_id:
        raise PermissionError("토큰 소유자(sub)와 요청 buyer_id가 일치하지 않습니다.")
    return claims


def verify_api_key(provided: str | None, expected: str) -> bool:
    """상수 시간 비교로 API Key를 검증한다."""
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


class TokenBucketRateLimiter:
    """클라이언트/경로별 스레드 안전 토큰 버킷 요청 속도 제한기."""

    def __init__(self, *, rate_per_minute: float = 120.0, burst: float | None = None):
        self.rate_per_sec = max(0.01, rate_per_minute / 60.0)
        self.capacity = float(burst if burst is not None else max(1.0, rate_per_minute / 2.0))
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def check_and_consume(self, key: str, *, cost: float = 1.0, now: float | None = None) -> tuple[bool, float]:
        """허용 여부와 거부 시 재시도 대기 초(retry_after)를 반환한다."""
        ts = time.monotonic() if now is None else now
        with self._lock:
            tokens, last_ts = self._buckets.get(key, (self.capacity, ts))
            elapsed = max(0.0, ts - last_ts)
            tokens = min(self.capacity, tokens + elapsed * self.rate_per_sec)
            if tokens >= cost:
                self._buckets[key] = (tokens - cost, ts)
                return True, 0.0
            missing = cost - tokens
            retry_after = missing / self.rate_per_sec
            self._buckets[key] = (tokens, ts)
            return False, round(retry_after, 2)

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


class RuntimeServerConfig(BaseModel):
    """환경변수 기반 프로덕션 서버 설정."""

    db_url: str = ":memory:"
    webhook_secret: str | None = None
    jwt_secret: str | None = None
    api_key: str | None = None
    cors_origins: list[str] = Field(default_factory=list)
    rate_limit_per_min: float | None = None

    @classmethod
    def from_env(cls) -> RuntimeServerConfig:
        raw_db = os.getenv("FCC_DB_URL", "").strip()
        if not raw_db:
            buyer_dir = os.getenv("FCC_BUYER_DB_DIR", "").strip()
            if buyer_dir:
                raw_db = str(Path(buyer_dir) / "commerce_orders.sqlite3")
            else:
                raw_db = ":memory:"

        cors_raw = os.getenv("FCC_CORS_ORIGINS", "").strip()
        cors = [o.strip() for o in cors_raw.split(",") if o.strip()]

        rl_raw = os.getenv("FCC_RATE_LIMIT_PER_MIN", "").strip()
        rl_val = float(rl_raw) if rl_raw else None

        return cls(
            db_url=raw_db,
            webhook_secret=os.getenv("FCC_WEBHOOK_SECRET") or None,
            jwt_secret=os.getenv("FCC_JWT_SECRET") or None,
            api_key=os.getenv("FCC_API_KEY") or None,
            cors_origins=cors,
            rate_limit_per_min=rl_val,
        )
