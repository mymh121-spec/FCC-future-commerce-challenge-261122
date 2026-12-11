"""OpenTelemetry API 기반 분산 트레이싱 스팬 및 스레드 안전 지연/오류 메트릭 레지스트리.

모든 스팬 속성은 pii_guard로 사전 마스킹해 개인정보가 로그·트레이스에 유출되지 않게 한다.
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from opentelemetry import trace
from pydantic import BaseModel, Field

from fcc_commerce.circuit_breaker import DEFAULT_CIRCUIT_BREAKERS, CircuitBreakerRegistry, CircuitState
from fcc_commerce.pii_guard import sanitize_payload_for_llm

_TRACER = trace.get_tracer("fcc_commerce")


class OperationMetricSnapshot(BaseModel):
    operation: str
    calls: int
    errors: int
    error_rate: float
    p50_ms: float
    p95_ms: float
    max_ms: float


class MetricsSummary(BaseModel):
    total_calls: int
    total_errors: int
    operations: list[OperationMetricSnapshot] = Field(default_factory=list)


class MetricsRegistry:
    """엔진 연산·API 엔드포인트·판매처 호출의 지연(p50/p95/max)과 오류율을 기록한다."""

    def __init__(self, max_samples_per_op: int = 512):
        self._lock = threading.RLock()
        self._max_samples = max_samples_per_op
        self._calls: dict[str, int] = {}
        self._errors: dict[str, int] = {}
        self._latencies: dict[str, deque[float]] = {}

    def record(self, operation: str, duration_ms: float, *, error: bool = False) -> None:
        with self._lock:
            self._calls[operation] = self._calls.get(operation, 0) + 1
            if error:
                self._errors[operation] = self._errors.get(operation, 0) + 1
            buf = self._latencies.setdefault(operation, deque(maxlen=self._max_samples))
            buf.append(max(0.0, duration_ms))

    def snapshot(self) -> MetricsSummary:
        with self._lock:
            ops: list[OperationMetricSnapshot] = []
            total_calls = 0
            total_errors = 0
            for op in sorted(self._calls):
                calls = self._calls[op]
                errs = self._errors.get(op, 0)
                total_calls += calls
                total_errors += errs
                samples = sorted(self._latencies.get(op, ()))
                if samples:
                    p50 = samples[int(0.50 * (len(samples) - 1))]
                    p95 = samples[int(0.95 * (len(samples) - 1))]
                    mx = samples[-1]
                else:
                    p50 = p95 = mx = 0.0
                ops.append(
                    OperationMetricSnapshot(
                        operation=op,
                        calls=calls,
                        errors=errs,
                        error_rate=round(errs / max(1, calls), 4),
                        p50_ms=round(p50, 2),
                        p95_ms=round(p95, 2),
                        max_ms=round(mx, 2),
                    )
                )
            return MetricsSummary(total_calls=total_calls, total_errors=total_errors, operations=ops)

    def reset(self) -> None:
        with self._lock:
            self._calls.clear()
            self._errors.clear()
            self._latencies.clear()


DEFAULT_METRICS = MetricsRegistry()


@contextmanager
def traced_operation(
    operation: str,
    *,
    attributes: dict[str, Any] | None = None,
    registry: MetricsRegistry = DEFAULT_METRICS,
):
    """OpenTelemetry 스팬을 열고 PII가 제거된 속성과 실행 시간/오류를 기록한다."""
    t0 = time.perf_counter()
    safe_attrs = sanitize_payload_for_llm(attributes or {})
    had_error = False
    with _TRACER.start_as_current_span(operation) as span:
        for key, value in safe_attrs.items():
            if isinstance(value, (str, int, float, bool)):
                span.set_attribute(f"fcc.{key}", value)
        try:
            yield span
        except Exception as exc:
            had_error = True
            span.record_exception(exc)
            raise
        finally:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            span.set_attribute("fcc.duration_ms", round(elapsed_ms, 2))
            registry.record(operation, elapsed_ms, error=had_error)


def new_request_id() -> str:
    return f"req_{uuid4().hex[:12]}"


def format_structured_log(
    *,
    level: str,
    event: str,
    request_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> str:
    """PII를 자동 마스킹한 단일 행 JSON 구조화 로그를 생성한다."""
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "level": level.upper(),
        "event": event,
        "request_id": request_id or new_request_id(),
        "details": sanitize_payload_for_llm(details or {}),
    }
    return json.dumps(record, ensure_ascii=False, default=str)


def _prom_escape(label_val: str) -> str:
    return label_val.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render_prometheus_metrics(
    registry: MetricsRegistry = DEFAULT_METRICS,
    breakers: CircuitBreakerRegistry = DEFAULT_CIRCUIT_BREAKERS,
) -> str:
    """Prometheus 텍스트 exposition 포맷(v0.0.4)으로 메트릭과 서킷 브레이커 상태를 직렬화한다."""
    snap = registry.snapshot()
    lines = [
        "# HELP fcc_operation_calls_total Total operation invocations",
        "# TYPE fcc_operation_calls_total counter",
    ]
    for op in snap.operations:
        lbl = _prom_escape(op.operation)
        lines.append(f'fcc_operation_calls_total{{operation="{lbl}"}} {op.calls}')

    lines.extend(
        [
            "# HELP fcc_operation_errors_total Total failed operation invocations",
            "# TYPE fcc_operation_errors_total counter",
        ]
    )
    for op in snap.operations:
        lbl = _prom_escape(op.operation)
        lines.append(f'fcc_operation_errors_total{{operation="{lbl}"}} {op.errors}')

    lines.extend(
        [
            "# HELP fcc_operation_latency_p95_ms P95 latency in milliseconds",
            "# TYPE fcc_operation_latency_p95_ms gauge",
        ]
    )
    for op in snap.operations:
        lbl = _prom_escape(op.operation)
        lines.append(f'fcc_operation_latency_p95_ms{{operation="{lbl}"}} {op.p95_ms}')

    state_num = {CircuitState.CLOSED: 0, CircuitState.HALF_OPEN: 1, CircuitState.OPEN: 2}
    lines.extend(
        [
            "# HELP fcc_circuit_breaker_state Circuit breaker state (0=closed, 1=half_open, 2=open)",
            "# TYPE fcc_circuit_breaker_state gauge",
        ]
    )
    for cb in breakers.snapshots():
        tgt = _prom_escape(cb.target)
        lines.append(f'fcc_circuit_breaker_state{{target="{tgt}"}} {state_num[cb.state]}')

    return "\n".join(lines) + "\n"
