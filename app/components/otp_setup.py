"""
app/components/otp_setup.py — OTP 등록 화면 (회원가입·재등록·관리자 공용)
"""

import streamlit as st

from app.components.auth import confirm_current_otp
from core.auth import generate_qr_code, verify_otp


def otp_setup(account: str, secret: str, *, input_key: str, done_key: str, cancel_key: str,
              cancel_label: str = "취소", current_key: str | None = None) -> str | None:
    """
    QR 코드와 입력란을 그린다.

    Args:
        current_key: 이미 쓰는 OTP를 바꾸는 화면이면 지정. 현재 코드도 확인한다.

    Returns:
        새 코드(와 필요하면 현재 코드)가 확인되면 "done", 취소하면 "cancel", 그 외 None.
    """
    st.write("아래 QR 코드를 Google Authenticator 앱으로 스캔하세요.")
    _, qr_col, _ = st.columns([1, 2, 1])
    with qr_col:
        st.image(generate_qr_code(account, secret), use_container_width=True)

    current = ""
    if current_key:
        current = st.text_input("현재 OTP 코드 (지금 쓰는 등록)", max_chars=6, key=current_key,
                                help="기기를 잃어버렸다면 관리자에게 OTP 초기화를 요청하세요.")
    code = st.text_input("새 QR의 6자리 코드", max_chars=6, key=input_key, placeholder="123456")

    col_cancel, col_done = st.columns(2)
    if col_cancel.button(cancel_label, key=cancel_key, use_container_width=True):
        return "cancel"
    if not col_done.button("등록 완료", type="primary", key=done_key, use_container_width=True):
        return None
    if not verify_otp(secret, code):
        st.error("OTP 코드가 올바르지 않습니다. 앱 시간 동기화를 확인하고 다시 시도하세요.")
        return None
    if current_key:
        ok, message = confirm_current_otp(account, current)
        if not ok:
            st.error(message)
            return None
    return "done"
