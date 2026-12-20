import json
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from fcc_commerce.freellmapi import DESKTOP, SERVER, FreeLLMAPIError, check_connection, suggest_search
from fcc_commerce.nl_parser import parse_purchase_request
from fcc_commerce.repository import CommerceDatabase

APP = Path(__file__).resolve().parents[1] / "api_data" / "search_app.py"


def completion(content):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


@pytest.fixture
def isolated_dashboard(monkeypatch, tmp_path):
    monkeypatch.setenv("FCC_BUYER_DB_DIR", str(tmp_path))
    init_db = CommerceDatabase.__init__
    monkeypatch.setattr(CommerceDatabase, "__init__", lambda self, path: init_db(self))
    st.cache_resource.clear()
    try:
        yield
    finally:
        st.cache_resource.clear()


def test_basic_search_without_any_llm_key(monkeypatch, isolated_dashboard):
    search = Mock(return_value={"market": "JP", "items": []})
    gateway = Mock(side_effect=AssertionError("unexpected FreeLLMAPI request"))
    monkeypatch.setattr("direct_shipping.search", search)
    monkeypatch.setattr("market_rates.get_market_rates", lambda **kwargs: {})
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", gateway)
    app = AppTest.from_file(str(APP), default_timeout=20).run()
    assert not app.toggle(key="fcc_use_free").value
    app.text_input(key="search_request").input("일본에서 소니 WH-1000XM5 두 개를 총 95만 원 안에서 찾아줘").run()
    assert any("950,000원" in s.value and "수량: 2" in s.value for s in app.success)
    app.button(key="apply_basic_search").click().run()
    assert app.text_input(key="keyword").value == "소니 WH-1000XM5"
    assert app.selectbox(key="search_market").value == "JP"
    next(b for b in app.button if b.label == "검색").click().run()
    assert not app.exception
    search.assert_called_once_with("JP", "소니 WH-1000XM5", limit=5, postal_code=None)
    app.text_input(key="search_request").input("에어팟 프로 2개 찾아줘").run()
    app.button(key="apply_basic_search").click().run()
    assert app.text_input(key="keyword").value == "에어팟 프로"
    assert app.selectbox(key="search_market").value == "JP"
    gateway.assert_not_called()


def test_basic_search_preserves_pack_size_and_domestic_market():
    parsed = parse_purchase_request("국내에서 물티슈 10개입 두 묶음을 총 20,000원 이하로 찾아줘")
    assert (parsed.keyword, parsed.market_hint, parsed.budget_krw) == ("물티슈 10개입", "KR", 20000)
    assert parsed.requested_quantity == 2


def test_local_search_sessions_and_explicit_actions(monkeypatch, isolated_dashboard):
    calls = []

    def gateway(self, request):
        calls.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "test"}]})
        if request.headers["authorization"] == "Bearer invalid-key":
            return httpx.Response(401, text="bad key invalid-key")
        return completion(
            '```json\n{"keyword":"만년필 F촉","market":"JP","requested_quantity":2,'
            '"budget_krw":50000,"deadline_kr":"2027-01-02"}\n```'
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", gateway)
    first = AppTest.from_file(str(APP), default_timeout=20).run()
    assert not first.exception
    first.toggle(key="fcc_use_free").set_value(True).run()
    assert first.button(key="fcc_free_run").disabled
    first.text_input(key="fcc_free_key").input("first-key").run()
    first.text_input(key="search_request").input("일본에서 만년필 F촉 두 개 5만 원 이하 010-1234-5678").run()
    assert not calls
    first.button(key="fcc_free_check").click().run()
    assert len(calls) == 1 and str(calls[0].url) == DESKTOP + "/models"
    assert not calls[0].content
    first.button(key="fcc_free_run").click().run()
    assert not first.exception
    assert first.text_input(key="keyword").value == ""
    req = calls[1]
    assert str(req.url) == DESKTOP + "/chat/completions"
    assert req.headers["authorization"] == "Bearer first-key"
    body = json.loads(req.content)
    assert body["model"] == "auto"
    assert "first-key" not in str(body) and "010-1234-5678" not in str(body)
    assert "만년필" in body["messages"][1]["content"]
    assert "[REDACTED:KR_PHONE]" in body["messages"][1]["content"]
    assert any("50,000원" in c.value and "2027-01-02" in c.value for c in first.caption)
    first.button(key="fcc_free_apply").click().run()
    assert first.text_input(key="keyword").value == "만년필 F촉"
    assert first.selectbox(key="search_market").value == "JP"
    assert len(calls) == 2

    second = AppTest.from_file(str(APP), default_timeout=20).run()
    second.toggle(key="fcc_use_free").set_value(True).run()
    assert second.text_input(key="fcc_free_key").value == ""
    assert "fcc_suggestion" not in second.session_state
    second.text_input(key="fcc_free_key").input("invalid-key").run()
    second.text_input(key="search_request").input("생수 두 묶음").run()
    second.button(key="fcc_free_run").click().run()
    assert not second.exception
    assert calls[-1].headers["authorization"] == "Bearer invalid-key"
    assert any("인증" in w.value for w in second.warning)
    assert all("invalid-key" not in w.value for w in second.warning)
    assert any("수량: 2" in s.value for s in second.success)
    first.text_input(key="search_request").input("다른 요청").run()
    assert "fcc_suggestion" not in first.session_state
    assert first.text_input(key="fcc_free_key").value == "first-key"
    first.button(key="fcc_free_clear").click().run()
    assert first.text_input(key="fcc_free_key").value == ""
    second.selectbox(key="fcc_free_endpoint").select(SERVER).run()
    assert second.text_input(key="fcc_free_key").value == ""
    second.text_input(key="fcc_free_key").input("second-key").run()
    second.toggle(key="fcc_use_free").set_value(False).run()
    second.toggle(key="fcc_use_free").set_value(True).run()
    assert second.text_input(key="fcc_free_key").value == ""
    assert len(calls) == 3


def test_truncated_completion_is_never_applied(monkeypatch):
    response = httpx.Response(
        200, json={"choices": [{"finish_reason": "length", "message": {"content": '{"keyword":"만년필"}'}}]}
    )
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, req: response)
    with pytest.raises(FreeLLMAPIError, match="끝내지 못했습니다"):
        suggest_search("만년필 두 개", base_url=DESKTOP, api_key="test-key", model="auto", markets={"KR": "한국"})


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        '{"keyword":"  "}',
        '{"keyword":"생수","market":"UNKNOWN"}',
        '{"keyword":"생수","budget_krw":-5000}',
        '{"keyword":"생수","requested_quantity":true}',
        '{"keyword":"생수","execute_order":true}',
    ],
)
def test_invalid_suggestion_never_applied(monkeypatch, content):
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, req: completion(content))
    with pytest.raises(FreeLLMAPIError, match="검색 조건"):
        suggest_search("생수", base_url=SERVER, api_key="test-key", model="auto", markets={"KR": "한국"})


def test_key_never_sent_to_custom_hosts_or_redirects(monkeypatch):
    urls = []

    def redirect(self, request):
        urls.append(str(request.url))
        return httpx.Response(307, headers={"Location": "https://wrong.example"})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", redirect)
    for url, key in [("https://wrong.example", "test-key"), (DESKTOP, ""), (SERVER, "test-key")]:
        with pytest.raises(FreeLLMAPIError):
            check_connection(url, key)
    assert urls == [SERVER + "/models"]
