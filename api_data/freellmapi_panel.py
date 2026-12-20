"""Local Streamlit controls. Credentials live only in this session's password widget."""

import streamlit as st
from fcc_commerce.freellmapi import DESKTOP, SERVER, FreeLLMAPIError, check_connection, suggest_search


def reset_suggestion():
    st.session_state.pop("fcc_suggestion", None)


def _clear_key():
    st.session_state["fcc_free_key"] = ""
    reset_suggestion()


def render_freellmapi(text: str, markets: dict[str, str]) -> bool:
    """Return whether a proposal is shown in place of the usual rule-based result."""
    if st.get_option("server.address") not in ("127.0.0.1", "::1", "localhost"):
        return False
    if not st.toggle("FreeLLMAPI 사용", key="fcc_use_free", on_change=_clear_key):
        return False

    with st.container(border=True):
        st.caption(
            "이 PC의 FreeLLMAPI 통합 키는 현재 세션에서만 사용합니다. "
            "구매 조건 정리를 누르면 감지된 개인정보를 가린 요청문이 설정한 모델 제공자에게 전달됩니다. "
            "주소와 결제 정보는 입력하지 마세요."
        )
        endpoint, selection = st.columns([3, 2])
        base_url = endpoint.selectbox(
            "FreeLLMAPI 주소",
            [DESKTOP, SERVER],
            format_func=lambda url: ("데스크톱" if url == DESKTOP else "로컬 서버") + f" · {url}",
            key="fcc_free_endpoint",
            on_change=_clear_key,
        )
        model = selection.text_input(
            "모델", value="auto", key="fcc_free_model", on_change=reset_suggestion, max_chars=160
        )
        key = st.text_input(
            "FreeLLMAPI 통합 키",
            type="password",
            autocomplete="off",
            key="fcc_free_key",
            on_change=reset_suggestion,
            placeholder="FreeLLMAPI 대시보드에서 복사한 본인 키",
        )
        ready = bool(key.strip())
        analyze, check, clear = st.columns(3)
        run = analyze.button(
            "구매 조건 정리",
            key="fcc_free_run",
            type="primary",
            disabled=not (ready and text.strip() and model.strip()),
        )
        verify = check.button("연결 확인", key="fcc_free_check", disabled=not ready)
        clear.button("키 지우기", on_click=_clear_key, key="fcc_free_clear", disabled=not key)
        try:
            if verify:
                count = check_connection(base_url, key)
                st.success(f"통합 키 인증 성공 · 모델 목록 {count}개를 확인했습니다. 추론은 실행하지 않았습니다.")
            if run:
                reset_suggestion()
                with st.spinner("구매 조건을 정리하고 있습니다."):
                    st.session_state.fcc_suggestion = suggest_search(
                        text, base_url=base_url, api_key=key, model=model, markets=markets
                    )
        except FreeLLMAPIError as exc:
            reset_suggestion()
            st.warning(f"{exc} 기본 검색은 계속 사용할 수 있습니다.")

        proposal = st.session_state.get("fcc_suggestion")
        if proposal is None:
            return False
        st.text(f"추천 검색어   {proposal.keyword}")
        details = [markets[proposal.market] if proposal.market else "현재 구매 국가 유지"]
        if proposal.requested_quantity:
            details.append(f"수량 {proposal.requested_quantity:,}")
        if proposal.budget_krw:
            details.append(f"예산 {proposal.budget_krw:,}원")
        if proposal.deadline_kr:
            details.append(f"수령 기한 {proposal.deadline_kr}")
        st.caption(" · ".join(details))
        st.caption("수량·예산·기한은 확인용입니다. 아래에서 검색어와 구매 국가를 확인한 뒤 검색하세요.")
        if st.button("검색어와 구매 국가 적용", key="fcc_free_apply"):
            st.session_state.keyword = proposal.keyword
            if proposal.market:
                st.session_state.search_market = proposal.market
        return True
