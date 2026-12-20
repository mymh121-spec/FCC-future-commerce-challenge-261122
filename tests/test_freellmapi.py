import json
from pathlib import Path

import httpx
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from fcc_commerce.freellmapi import DESKTOP, SERVER, FreeLLMAPIError, check_connection, suggest_search
from fcc_commerce.repository import CommerceDatabase

APP = Path(__file__).resolve().parents[1] / "api_data" / "search_app.py"


def completion(content):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def test_local_search_sessions_and_explicit_actions(monkeypatch, tmp_path):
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

    # Keep the dashboard's demo orders, price alerts and preferences isolated.
    monkeypatch.setenv("FCC_BUYER_DB_DIR", str(tmp_path))
    init_db = CommerceDatabase.__init__
    monkeypatch.setattr(CommerceDatabase, "__init__", lambda self, path: init_db(self))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", gateway)
    st.cache_resource.clear()
    try:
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
    finally:
        st.cache_resource.clear()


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
