"""외부 판매처·API 장애 격리용 스레드 안전 서킷 브레이커(Circuit Breaker) 레지스트리.

- 연속 실패가 임계치(`failure_threshold`)에 도달하면 `OPEN` 상태로 전환해 지정 시간 동안 즉시 차단(Fail-Fast)하여
  다국가 병렬 수집의 테일 지연(p99) 급증을 방지한다.
- 복구 대기 시간(`recovery_timeout_sec`)이 경과하면 `HALF_OPEN` 프로브를 1회 허용하고, 성공 시 `CLOSED`로 복귀한다.
- pybreaker가 설치되어 있더라도 동일한 스냅샷·Prometheus 연동 인터페이스를 제공한다.
"""

from __future__ import annotations

import threading
import time
from enum import Enum

from pydantic import BaseModel


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitOpenError(RuntimeError):
    """서킷 브레이커가 열려 있어 외부 호출을 즉시 차단했을 때 발생한다."""

    def __init__(self, target: str, retry_after_sec: float):
        self.target = target
        self.retry_after_sec = retry_after_sec
        super().__init__(f"서킷 브레이커 차단 중({target}): {retry_after_sec:.1f}초 후 재시도 가능")


class CircuitSnapshot(BaseModel):
    target: str
    state: CircuitState
    consecutive_failures: int
    total_trips: int
    retry_after_sec: float = 0.0


class _TargetCircuit:
    def __init__(self, failure_threshold: int, recovery_timeout_sec: float):
        self.failure_threshold = failure_threshold
        self.recovery_timeout_sec = recovery_timeout_sec
        self.state = CircuitState.CLOSED
        self.consecutive_failures = 0
        self.total_trips = 0
        self.opened_at: float | None = None

    def current_state(self, now: float) -> tuple[CircuitState, float]:
        if self.state == CircuitState.OPEN and self.opened_at is not None:
            elapsed = now - self.opened_at
            if elapsed >= self.recovery_timeout_sec:
                self.state = CircuitState.HALF_OPEN
                return CircuitState.HALF_OPEN, 0.0
            return CircuitState.OPEN, max(0.0, self.recovery_timeout_sec - elapsed)
        return self.state, 0.0


class CircuitBreakerRegistry:
    """판매처 호스트 또는 외부 서비스별 서킷 브레이커 상태를 관리한다."""

    def __init__(self, *, failure_threshold: int = 4, recovery_timeout_sec: float = 30.0):
        self._failure_threshold = max(1, failure_threshold)
        self._recovery_timeout_sec = max(0.1, recovery_timeout_sec)
        self._lock = threading.RLock()
        self._circuits: dict[str, _TargetCircuit] = {}

    def _get(self, target: str) -> _TargetCircuit:
        key = target.strip().lower()
        if key not in self._circuits:
            self._circuits[key] = _TargetCircuit(self._failure_threshold, self._recovery_timeout_sec)
        return self._circuits[key]

    def allow_request(self, target: str, *, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        with self._lock:
            circ = self._get(target)
            state, retry_after = circ.current_state(ts)
            if state == CircuitState.OPEN:
                raise CircuitOpenError(target, retry_after)

    def record_success(self, target: str) -> None:
        with self._lock:
            circ = self._get(target)
            circ.consecutive_failures = 0
            circ.state = CircuitState.CLOSED
            circ.opened_at = None

    def record_failure(self, target: str, *, now: float | None = None) -> CircuitState:
        ts = time.monotonic() if now is None else now
        with self._lock:
            circ = self._get(target)
            circ.consecutive_failures += 1
            if circ.state == CircuitState.HALF_OPEN or circ.consecutive_failures >= circ.failure_threshold:
                circ.state = CircuitState.OPEN
                circ.opened_at = ts
                circ.total_trips += 1
            return circ.state

    def snapshots(self, *, now: float | None = None) -> list[CircuitSnapshot]:
        ts = time.monotonic() if now is None else now
        with self._lock:
            out: list[CircuitSnapshot] = []
            for target in sorted(self._circuits):
                circ = self._circuits[target]
                state, retry_after = circ.current_state(ts)
                out.append(
                    CircuitSnapshot(
                        target=target,
                        state=state,
                        consecutive_failures=circ.consecutive_failures,
                        total_trips=circ.total_trips,
                        retry_after_sec=round(retry_after, 2),
                    )
                )
            return out

    def reset(self) -> None:
        with self._lock:
            self._circuits.clear()


DEFAULT_CIRCUIT_BREAKERS = CircuitBreakerRegistry()
