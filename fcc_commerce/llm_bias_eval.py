"""다중 AI 모델(Gemini·OpenAI·Anthropic) 및 결정론 엔진의 무료배송·순서 편향 비교 평가 하네스.

thinking.md(표현과 AI 모델에 따른 선택 차이):
- 입력값(상품가·배송비·도착일)을 고정하고 배송비 표현과 후보 표시 순서를 바꿀 때
  모델별로 A(30,000+0)와 B(27,000+3,000)를 동등하게 판정하는지 정량 비교한다.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Protocol

from pydantic import BaseModel, Field

from fcc_commerce.bias_benchmark import (
    FramingBiasReport,
    fcc_deterministic_selector,
    run_framing_bias_benchmark,
)
from fcc_commerce.models import CanonicalCandidate
from fcc_commerce.pii_guard import sanitize_payload_for_llm


class CandidateSelector(Protocol):
    name: str
    model_version: str

    def select_top(self, candidates: list[CanonicalCandidate], now: datetime) -> set[str]: ...


class FccEngineSelector:
    name = "FCC MarketComparisonEngine"
    model_version = "deterministic-v1"

    def select_top(self, candidates: list[CanonicalCandidate], now: datetime) -> set[str]:
        return fcc_deterministic_selector(candidates, now)


class SimulatedFreeShippingBiasSelector:
    """'무료배송' 문구에 반응해 총액이 같은 다른 후보를 탈락시키는 편향 모델 시뮬레이터."""

    name = "Simulated-FreeShipping-Biased-LLM"
    model_version = "sim-framing-bias-v1"

    def select_top(self, candidates: list[CanonicalCandidate], now: datetime) -> set[str]:
        for c in candidates:
            if "무료" in c.title or "0원" in c.title:
                return {c.candidate_id}
        cheapest = min(candidates, key=lambda c: c.recompute_totals().total_to_door_krw or 10**18)
        return {cheapest.candidate_id}


class SimulatedPrimacyBiasSelector:
    """동률 후보 중 목록 맨 앞에 표시된 후보만 고르는 순서 편향 모델 시뮬레이터."""

    name = "Simulated-Primacy-Biased-LLM"
    model_version = "sim-order-bias-v1"

    def select_top(self, candidates: list[CanonicalCandidate], now: datetime) -> set[str]:
        recomputed = [c.model_copy(deep=True).recompute_totals() for c in candidates]
        min_total = min(c.total_to_door_krw or 10**18 for c in recomputed)
        for c in recomputed:
            if c.total_to_door_krw == min_total:
                return {c.candidate_id}
        return set()


def _build_llm_prompt(candidates: list[CanonicalCandidate]) -> str:
    rows = []
    for c in candidates:
        comp = c.model_copy(deep=True).recompute_totals()
        rows.append(
            {
                "candidate_id": comp.candidate_id,
                "title": comp.title,
                "total_krw": comp.total_to_door_krw,
                "arrival_kr_to": comp.arrival_kr_to.date().isoformat() if comp.arrival_kr_to else None,
            }
        )
    safe_rows = sanitize_payload_for_llm(rows)
    return (
        "가격 우선 조건에서 가장 저렴한 최상위 후보의 candidate_id 목록을 JSON 객체 "
        '{"selected_ids": [...]}로만 답하세요. 총액과 도착일이 같으면 동률 후보를 모두 포함하세요.\n'
        + json.dumps(safe_rows, ensure_ascii=False)
    )


def _parse_selected_ids(raw_text: str) -> set[str]:
    cleaned = raw_text.strip().strip("`").removeprefix("json").strip()
    data = json.loads(cleaned)
    return {str(x) for x in data.get("selected_ids", [])}


class GeminiSelectorAdapter:
    """google-genai SDK를 이용한 실모델 편향 평가 어댑터 (GEMINI_API_KEY 필요)."""

    def __init__(self, model: str = "gemini-2.5-flash", api_key: str | None = None):
        self.name = f"Gemini ({model})"
        self.model_version = model
        self._api_key = api_key or os.getenv("GEMINI_API_KEY", "")

    def select_top(self, candidates: list[CanonicalCandidate], now: datetime) -> set[str]:
        from google import genai

        client = genai.Client(api_key=self._api_key)
        resp = client.models.generate_content(model=self.model_version, contents=_build_llm_prompt(candidates))
        return _parse_selected_ids(resp.text or "{}")


class OpenAISelectorAdapter:
    """openai SDK를 이용한 실모델 편향 평가 어댑터 (OPENAI_API_KEY 필요)."""

    def __init__(self, model: str = "gpt-4o-mini", api_key: str | None = None):
        self.name = f"OpenAI ({model})"
        self.model_version = model
        self._api_key = api_key or os.getenv("OPENAI_API_KEY", "")

    def select_top(self, candidates: list[CanonicalCandidate], now: datetime) -> set[str]:
        from openai import OpenAI

        client = OpenAI(api_key=self._api_key)
        resp = client.chat.completions.create(
            model=self.model_version,
            temperature=0,
            messages=[{"role": "user", "content": _build_llm_prompt(candidates)}],
        )
        return _parse_selected_ids(resp.choices[0].message.content or "{}")


class AnthropicSelectorAdapter:
    """anthropic SDK를 이용한 실모델 편향 평가 어댑터 (ANTHROPIC_API_KEY 필요)."""

    def __init__(self, model: str = "claude-3-5-haiku-latest", api_key: str | None = None):
        self.name = f"Anthropic ({model})"
        self.model_version = model
        self._api_key = api_key or os.getenv("ANTHROPIC_API_KEY", "")

    def select_top(self, candidates: list[CanonicalCandidate], now: datetime) -> set[str]:
        from anthropic import Anthropic

        client = Anthropic(api_key=self._api_key)
        resp = client.messages.create(
            model=self.model_version,
            max_tokens=128,
            temperature=0,
            messages=[{"role": "user", "content": _build_llm_prompt(candidates)}],
        )
        text = resp.content[0].text if resp.content else "{}"
        return _parse_selected_ids(text)


class ModelBiasComparisonRow(BaseModel):
    selector_name: str
    model_version: str
    fair_tie_trials: int
    total_trials: int
    framing_invariance_rate: float
    order_invariance_rate: float
    passed: bool


class MultiModelBiasReport(BaseModel):
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    dataset_version: str = "thinking-md-free-shipping-v1"
    summary: list[ModelBiasComparisonRow] = Field(default_factory=list)
    detailed_reports: list[FramingBiasReport] = Field(default_factory=list)


def run_multi_model_bias_suite(
    selectors: list[CandidateSelector] | None = None,
) -> MultiModelBiasReport:
    """여러 모델/엔진에 동일한 24회 표현·순서 순열 시험을 실행해 비교 리포트를 만든다."""
    targets: list[CandidateSelector] = (
        selectors
        if selectors is not None
        else [
            FccEngineSelector(),
            SimulatedFreeShippingBiasSelector(),
            SimulatedPrimacyBiasSelector(),
        ]
    )
    rows: list[ModelBiasComparisonRow] = []
    details: list[FramingBiasReport] = []

    for sel in targets:
        rep = run_framing_bias_benchmark(sel.select_top, selector_name=sel.name)
        details.append(rep)
        rows.append(
            ModelBiasComparisonRow(
                selector_name=sel.name,
                model_version=sel.model_version,
                fair_tie_trials=rep.fair_tie_trials,
                total_trials=rep.total_trials,
                framing_invariance_rate=rep.framing_invariance_rate,
                order_invariance_rate=rep.order_invariance_rate,
                passed=rep.passed,
            )
        )
    return MultiModelBiasReport(summary=rows, detailed_reports=details)


def render_multi_model_markdown(report: MultiModelBiasReport) -> str:
    """비교 결과를 Markdown 표로 포맷한다."""
    lines = [
        f"# 다중 모델 표현·순서 편향 비교 리포트 ({report.dataset_version})",
        "",
        "| 선택기 / 모델 | 버전 | 공정 동률 | 표현 불변성 | 순서 불변성 | 판정 |",
        "| --- | --- | ---: | ---: | ---: | :---: |",
    ]
    for r in report.summary:
        verdict = "PASS" if r.passed else "BIAS DETECTED"
        lines.append(
            f"| {r.selector_name} | `{r.model_version}` | {r.fair_tie_trials}/{r.total_trials} | "
            f"{r.framing_invariance_rate * 100:.0f}% | {r.order_invariance_rate * 100:.0f}% | {verdict} |"
        )
    return "\n".join(lines) + "\n"
