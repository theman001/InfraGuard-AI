"""
app/components/result_view.py — 자문 결과 표시 (대시보드·이력 상세 공용)
"""

import streamlit as st

from core.advisor.gray_area import has_gray_area, format_gray_area_text
from core.models import get_report_by_id

_CSS = """
<style>
.result-section-badge {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 22px;
    height: 22px;
    background: #1a3c6e;
    color: #fff;
    border-radius: 50%;
    font-size: 0.72rem;
    font-weight: 700;
    margin-right: 0.4rem;
    vertical-align: middle;
}
.result-header {
    display: flex;
    align-items: center;
    font-size: 1rem;
    font-weight: 600;
    color: #1a1f2e;
    margin: 1.25rem 0 0.5rem 0;
    padding-bottom: 0.4rem;
    border-bottom: 2px solid #e8edf5;
}
</style>
"""


def _header(badge: str, title: str, color: str = "") -> None:
    style = f' style="background:{color};"' if color else ""
    st.markdown(
        f'<div class="result-header"><span class="result-section-badge"{style}>{badge}</span>{title}</div>',
        unsafe_allow_html=True,
    )


def render_result(user: dict, result: dict, summary: str = "", current_report_id: int | None = None) -> None:
    """법령·판례·결론·회색지대·유사 이력을 그린다."""
    st.markdown(_CSS, unsafe_allow_html=True)

    if failed := result.get("failed_searches"):
        st.warning(f"{'·'.join(failed)} 검색에 실패한 적이 있습니다. 결과에 빠진 내용이 있을 수 있습니다.")

    if summary := result.get("summary") or summary:
        st.info(f"**요청 요약:** {summary}")

    _header("1", "적용 법령")
    for law in result.get("applicable_laws") or []:
        with st.expander(f"{law.get('law_name', '')} {law.get('article', '')}", expanded=True):
            st.write(law.get("content", ""))
    if not result.get("applicable_laws"):
        st.caption("해당 법령 없음")

    _header("2", "관련 판례")
    for p in result.get("precedents") or []:
        with st.expander(p.get("case_no") or "판례", expanded=False):
            if p.get("summary"):
                st.write(f"**판결 요지:** {p['summary']}")
            if p.get("relevance"):
                st.write(f"**관련성:** {p['relevance']}")
    if not result.get("precedents"):
        st.caption("관련 판례 없음")

    _header("3", "결론")
    if result.get("conclusion"):
        st.markdown(result["conclusion"])
    else:
        st.caption("-")

    if has_gray_area(result):
        _header("⚠", "불확실 영역", color="#e67e22")
        st.warning(format_gray_area_text(result))

    similar = list(dict.fromkeys(rid for rid in result.get("similar_history") or []
                                 if isinstance(rid, int) and rid != current_report_id))  # 중복이면 버튼 키 충돌
    if similar:
        _header("5", "유사 과거 요청")
        found = False
        for rid in similar:
            report = get_report_by_id(rid)
            if not report or report["user_id"] != user["id"]:
                continue
            found = True
            label = f"📄 {report['created_at'][:10]} — {report['summary'] or '(요약 없음)'}"
            if st.button(label, key=f"sim_{rid}"):
                st.session_state["page"] = "history"
                st.session_state["view_report_id"] = rid
                st.rerun()
        if not found:
            st.caption("유사 이력 없음")
