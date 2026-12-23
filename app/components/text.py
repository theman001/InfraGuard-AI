"""
app/components/text.py — 화면에 넣는 사용자 입력값 처리
"""

import re


def md_escape(text: str) -> str:
    """st.markdown·st.write 등에 넣는 문자열의 마크다운·HTML 문법을 무력화한다."""
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|<>~:])", r"\\\1", text or "")
