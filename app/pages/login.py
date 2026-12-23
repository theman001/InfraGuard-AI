"""
app/pages/login.py — 로그인 / 회원가입 UI

로그인 탭:
  - 아이디 + OTP 입력
  - admin 최초 로그인(totp_enabled=False) 시 OTP 대신 설정 토큰 입력

회원가입 탭 (2단계):
  Step 1: 아이디 입력 + 중복 확인
  Step 2: QR 코드 표시 → OTP 검증 → 계정 생성 (관리자 승인 전까지 pending)
"""

import sqlite3

import streamlit as st
from app.components.auth import login_with_otp, login_admin_first, check_enrol_code
from app.components.otp_setup import otp_setup
from core.auth import generate_totp_secret
from core.models import USERNAME_RE, get_user_by_username, create_user, has_enrol_code, update_user_totp


_LOGIN_CSS = """
<style>
/* 로그인 페이지 전용 */
.login-hero {
    text-align: center;
    padding: 2.5rem 0 1.5rem 0;
}
.login-hero .brand-icon {
    font-size: 3rem;
    line-height: 1;
    margin-bottom: 0.5rem;
}
.login-hero h1 {
    font-size: 1.75rem !important;
    font-weight: 700 !important;
    color: #1a3c6e !important;
    margin: 0 !important;
    letter-spacing: -0.03em;
}
.login-hero .brand-sub {
    font-size: 0.875rem;
    color: #6b7a99;
    margin-top: 0.35rem;
    font-weight: 400;
}
.login-card {
    background: #ffffff;
    border: 1px solid #dde3ed;
    border-radius: 16px;
    padding: 2rem 2rem 1.5rem 2rem;
    box-shadow: 0 4px 24px rgba(26,60,110,0.08);
    margin-bottom: 1.5rem;
}
.login-divider {
    height: 1px;
    background: #eef1f7;
    margin: 1.25rem 0;
}
.login-footer {
    text-align: center;
    color: #9ba8bf;
    font-size: 0.78rem;
    margin-top: 1rem;
}
</style>
"""


def render() -> None:
    st.markdown(_LOGIN_CSS, unsafe_allow_html=True)

    # 중앙 정렬을 위한 컬럼
    _, col_center, _ = st.columns([1, 2, 1])

    with col_center:
        # 브랜드 헤더
        st.markdown("""
        <div class="login-hero">
            <div class="brand-icon">⚖️</div>
            <h1>한국 법 자문 서비스</h1>
            <div class="brand-sub">AI 기반 법령 검색 및 법률 자문 플랫폼</div>
        </div>
        """, unsafe_allow_html=True)

        st.markdown('<div class="login-card">', unsafe_allow_html=True)

        tab_login, tab_register, tab_reenrol = st.tabs(["로그인", "회원가입", "OTP 재등록"])

        with tab_login:
            _render_login()

        with tab_register:
            _render_register()

        with tab_reenrol:
            _render_reenrol()

        st.markdown('</div>', unsafe_allow_html=True)

        st.markdown(
            '<div class="login-footer">보안을 위해 OTP(TOTP) 인증을 사용합니다.</div>',
            unsafe_allow_html=True,
        )


def _render_login() -> None:
    st.write("")
    username = st.text_input("아이디", key="login_username", placeholder="아이디 입력")

    # admin 최초 로그인 여부 판단
    is_admin_first = False
    if username.strip() == "admin":
        user = get_user_by_username("admin")
        if user and not user["totp_enabled"]:
            is_admin_first = True

    if is_admin_first:
        st.info("관리자 최초 로그인입니다. 서버 로그(또는 ADMIN_SETUP_TOKEN)의 설정 토큰을 입력하세요.")
        setup_token = st.text_input("설정 토큰", type="password", key="login_setup_token")
        if st.button("관리자 최초 로그인", type="primary", key="btn_admin_first", use_container_width=True):
            ok, msg = login_admin_first(username, setup_token)
            if ok:
                for key in ("login_username", "login_otp", "login_setup_token"):
                    st.session_state.pop(key, None)
                st.rerun()
            else:
                st.error(msg)
    else:
        otp_code = st.text_input("OTP 코드", max_chars=6, key="login_otp", placeholder="6자리 숫자")
        st.write("")
        if st.button("로그인", type="primary", key="btn_login", use_container_width=True):
            if not username.strip():
                st.error("아이디를 입력하세요.")
            elif not otp_code.strip():
                st.error("OTP 코드를 입력하세요.")
            else:
                ok, msg = login_with_otp(username, otp_code)
                if ok:
                    for key in ("login_username", "login_otp"):
                        st.session_state.pop(key, None)
                    st.rerun()
                else:
                    st.error(msg)


def _render_register() -> None:
    st.write("")
    step = st.session_state.get("register_step", 1)

    if step == 1:
        _register_step1()
    else:
        _register_step2()


def _register_step1() -> None:
    st.caption("사용할 아이디를 입력하세요. (영문·숫자·밑줄 3~32자)")
    username = st.text_input("아이디", key="reg_username", placeholder="영문/숫자/밑줄 3~32자")

    st.write("")
    if st.button("다음 →", type="primary", key="btn_reg_next", use_container_width=True):
        username = username.strip()
        if not USERNAME_RE.fullmatch(username):
            st.error("아이디는 영문·숫자·밑줄 3~32자여야 합니다.")
            return
        if get_user_by_username(username):
            st.error("이미 사용 중인 아이디입니다.")
            return

        secret = generate_totp_secret()
        st.session_state["register_step"] = 2
        st.session_state["register_username"] = username
        st.session_state["register_secret"] = secret
        st.rerun()


def _register_step2() -> None:
    username = st.session_state.get("register_username", "")
    secret = st.session_state.get("register_secret", "")

    st.markdown(f"**아이디:** `{username}`")
    action = otp_setup(username, secret, input_key="reg_otp", done_key="btn_reg_done",
                       cancel_key="btn_reg_back", cancel_label="← 이전")
    if not action:
        return

    keys = ("register_step", "register_username", "register_secret")
    if action == "done":
        try:
            create_user(username, secret)
        except sqlite3.IntegrityError:
            st.error("이미 사용 중인 아이디입니다. '← 이전'에서 다른 아이디를 고르세요.")
            return
    for key in keys:
        st.session_state.pop(key, None)
    if action == "cancel":
        st.rerun()
    st.success("가입 신청이 완료됐습니다. 관리자 승인 후 로그인할 수 있습니다.")


def _render_reenrol() -> None:
    """관리자가 OTP를 초기화한 계정의 재등록."""
    st.write("")
    keys = ("reenrol_name", "reenrol_given_code", "reenrol_secret")

    if "reenrol_secret" not in st.session_state:
        st.caption("관리자가 OTP를 초기화하면서 알려준 재등록 코드를 입력하세요.")
        username = st.text_input("아이디", key="reenrol_username").strip()
        code = st.text_input("재등록 코드", type="password", key="reenrol_code").strip()
        if st.button("다음 →", type="primary", key="btn_reenrol_next", use_container_width=True):
            ok, message = check_enrol_code(username, code)
            if not ok:
                st.error(message)
                return
            st.session_state.update(reenrol_name=username, reenrol_given_code=code,
                                    reenrol_secret=generate_totp_secret())
            st.rerun()
        return

    username = st.session_state["reenrol_name"]
    secret = st.session_state["reenrol_secret"]
    action = otp_setup(username, secret, input_key="reenrol_otp", done_key="btn_reenrol_done",
                       cancel_key="btn_reenrol_back", cancel_label="← 이전")
    if not action:
        return
    # 그 사이 만료됐거나 다른 곳에서 이미 쓴 코드면 저장하지 않는다
    valid = action == "done" and has_enrol_code(username, st.session_state["reenrol_given_code"])
    if valid:
        update_user_totp(username, secret, 1)
    for key in keys:
        st.session_state.pop(key, None)
    if action == "cancel":
        st.rerun()
    if valid:
        st.success("OTP를 등록했습니다. 로그인 탭에서 로그인하세요.")
    else:
        st.error("재등록 코드가 만료됐습니다. 관리자에게 다시 요청하세요.")
