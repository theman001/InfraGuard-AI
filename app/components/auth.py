"""
app/components/auth.py — Streamlit 세션 기반 인증 헬퍼

세션 유지 방식:
  - 로그인 시: 토큰 생성 → DB 저장 → session_state["_pending_cookie"] 예약
  - main.py가 CookieManager를 렌더한 뒤 예약된 쿠키를 설정 (JS 실행 보장)
  - 새로고침 시: st.context.cookies(HTTP 헤더)에서 토큰 읽기 → 복원
  - 매 렌더: 토큰으로 DB의 status·role·만료를 다시 확인
  - 로그아웃 시: 서버 세션 삭제 + session_state 비우기 → 쿠키 삭제 예약 → main.py에서 처리
    (st.context.cookies에는 최초 요청의 쿠키만 있어 토큰을 session_state["_session_token"]에도 보관)

핵심: mgr.set()을 st.rerun() 이전 같은 렌더 사이클에서 호출하면
      JS가 실행되기 전에 WebSocket이 재연결돼 쿠키가 저장되지 않음.
      → set/delete를 다음 렌더로 지연해 CookieManager 렌더 후 처리.
"""

import os
import secrets
from datetime import datetime, timedelta

import streamlit as st
import extra_streamlit_components as stx

from core.models import (
    get_user_by_username,
    create_session_token,
    get_session_user,
    delete_session_token,
    register_login_attempt,
    clear_login_attempts,
    consume_otp_step,
    has_enrol_code,
)
from core.auth import otp_step, admin_setup_token

_COOKIE_NAME = "infraguard_session"
_SESSION_DAYS = 7
_BAD_LOGIN = "아이디 또는 OTP 코드가 올바르지 않습니다. 한 번 사용한 코드는 다시 쓸 수 없습니다."


# ─────────────────────────────────────────────────────────────────────────────
# 쿠키 읽기: st.context.cookies (HTTP 헤더, 동기, 항상 신뢰 가능)
# 쿠키 쓰기/삭제: main.py에서 CookieManager 렌더 후 처리 (지연 방식)
# ─────────────────────────────────────────────────────────────────────────────

def _read_cookie(name: str) -> str | None:
    """HTTP 요청 헤더에서 직접 쿠키 읽기."""
    return st.context.cookies.get(name)


def _behind_https() -> bool:
    """HTTPS로 접속했으면 쿠키에 Secure를 붙인다. 프록시 때문에 주소가 http로 보이면 COOKIE_SECURE=1."""
    return os.environ.get("COOKIE_SECURE") == "1" or (st.context.url or "").startswith("https://")


def process_pending_cookie(mgr: stx.CookieManager) -> None:
    """
    main.py에서 CookieManager 렌더 직후 호출.
    예약된 쿠키 set/delete를 처리한다.
    """
    if "_pending_cookie" in st.session_state:
        token, expires = st.session_state.pop("_pending_cookie")
        mgr.set(_COOKIE_NAME, token, expires_at=expires, secure=_behind_https() or None)

    if st.session_state.pop("_pending_cookie_delete", False):
        try:
            mgr.delete(_COOKIE_NAME)
        except KeyError:
            # 쿠키 목록을 아직 못 읽은 렌더: 삭제 명령은 이미 전송됐고 라이브러리의 내부 del만 실패한다
            pass


# ─────────────────────────────────────────────────────────────────────────────
# 세션 복원·재확인 — main.py에서 매 렌더 호출
# ─────────────────────────────────────────────────────────────────────────────

def restore_session() -> None:
    """
    매 렌더에서 호출. 세션 토큰으로 DB의 현재 상태를 다시 확인한다.
    토큰은 이번 접속에서 로그인했으면 session_state, 새로고침이면 쿠키에 있다.
    """
    logged_in = bool(st.session_state.get("user"))
    token = st.session_state.get("_session_token") or _read_cookie(_COOKIE_NAME)
    user = get_session_user(token) if token else None

    if user:
        st.session_state["_session_token"] = token
        _apply_session(user)
    elif logged_in:
        _end_session()  # 정지·삭제·만료·다른 곳에서의 폐기
    elif token:
        st.session_state["_pending_cookie_delete"] = True


# ─────────────────────────────────────────────────────────────────────────────
# 공개 API
# ─────────────────────────────────────────────────────────────────────────────

def get_current_user() -> dict | None:
    return st.session_state.get("user")


def navigate(page: str) -> None:
    st.session_state["page"] = page
    st.rerun()


def logout() -> None:
    _end_session()
    st.rerun()


def _end_session() -> None:
    """서버 세션을 삭제하고 화면 상태를 모두 비운다 (다음 사용자에게 남지 않게)."""
    token = st.session_state.get("_session_token") or _read_cookie(_COOKIE_NAME)
    if token:
        delete_session_token(token)
    st.session_state.clear()
    # 쿠키 삭제는 다음 렌더(main.py CookieManager 렌더 후)로 예약
    st.session_state.update(user=None, page="login", _pending_cookie_delete=True)


def login_with_otp(username: str, otp_code: str) -> tuple[bool, str]:
    """일반 로그인 (OTP 등록된 계정). 실패 메시지는 계정 존재 여부와 무관하게 같다."""
    clean_username = username.strip()
    if not clean_username:
        return False, "아이디를 입력하세요."

    if blocked := _too_many_attempts(clean_username):
        return False, blocked

    user = get_user_by_username(clean_username)
    step = otp_step(user["totp_secret"], otp_code) if user and user["totp_enabled"] else None
    if step is None:
        return False, _BAD_LOGIN
    # 계정 상태는 OTP를 통과한 본인에게만 알려준다
    if user["status"] != "active":
        clear_login_attempts(clean_username)
        if user["status"] == "pending":
            return False, "관리자 승인 대기 중인 계정입니다."
        return False, "정지된 계정입니다. 관리자에게 문의하세요."
    if not consume_otp_step(user["id"], step):
        return False, _BAD_LOGIN
    clear_login_attempts(clean_username)

    _set_session(user)
    return True, ""


def _too_many_attempts(username: str) -> str:
    """시도를 기록하고, 잠겨 있으면 안내 문구를 반환한다 (로그인·재등록·OTP 교체 공용)."""
    wait = register_login_attempt(username)
    return f"시도가 너무 많습니다. 약 {(wait + 59) // 60}분 뒤에 다시 시도하세요." if wait else ""


def confirm_current_otp(username: str, otp_code: str) -> tuple[bool, str]:
    """OTP를 바꾸기 전에 지금 쓰는 OTP를 확인한다."""
    if blocked := _too_many_attempts(username):
        return False, blocked
    user = get_user_by_username(username)
    step = otp_step(user["totp_secret"], otp_code) if user else None
    if step is None or not consume_otp_step(user["id"], step):
        return False, "현재 OTP 코드가 올바르지 않습니다. 한 번 사용한 코드는 다시 쓸 수 없습니다."
    clear_login_attempts(username)
    return True, ""


def check_enrol_code(username: str, code: str) -> tuple[bool, str]:
    """관리자가 OTP를 초기화하며 발급한 재등록 코드 확인."""
    if blocked := _too_many_attempts(username):
        return False, blocked
    if not has_enrol_code(username, code.strip()):
        return False, "아이디 또는 재등록 코드가 올바르지 않거나 만료됐습니다."
    clear_login_attempts(username)
    return True, ""


def login_admin_first(username: str, setup_token: str) -> tuple[bool, str]:
    """admin 최초 로그인 — totp_enabled=0인 admin 계정만, 서버의 설정 토큰으로 OTP 없이 허용."""
    if username.strip() != "admin":
        return False, "등록되지 않은 아이디입니다."

    user = get_user_by_username("admin")
    if not user:
        return False, "admin 계정을 찾을 수 없습니다."
    if user["totp_enabled"]:
        return False, "이미 OTP가 등록된 계정입니다. OTP 코드를 입력하세요."
    if user["status"] == "suspended":
        return False, "정지된 계정입니다."
    if not secrets.compare_digest(setup_token.strip().encode(), admin_setup_token().encode()):
        return False, "설정 토큰이 올바르지 않습니다. 서버 로그를 확인하세요."

    _set_session(user)
    return True, ""


def require_login() -> None:
    if not get_current_user():
        st.session_state["page"] = "login"
        st.rerun()


def require_admin() -> None:
    require_login()
    user = get_current_user()
    if user and user["role"] != "admin":
        st.warning("접근 권한이 없습니다.")
        navigate("dashboard")


# ─────────────────────────────────────────────────────────────────────────────
# 내부 헬퍼
# ─────────────────────────────────────────────────────────────────────────────

def _set_session(user: dict) -> None:
    """
    로그인 성공 시: 토큰 생성 → DB 저장 → 쿠키 예약 → session_state 설정.
    쿠키 set은 main.py에서 CookieManager 렌더 후 처리 (JS 실행 보장).
    """
    token = secrets.token_urlsafe(32)
    expires_at_str = (datetime.now() + timedelta(days=_SESSION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    expires_at_dt  = datetime.now() + timedelta(days=_SESSION_DAYS)

    create_session_token(user["id"], token, expires_at_str)
    st.session_state["_session_token"] = token

    # 쿠키 저장을 다음 렌더로 예약 (st.rerun()과의 race condition 방지)
    st.session_state["_pending_cookie"] = (token, expires_at_dt)

    _apply_session(user)


def _apply_session(user: dict) -> None:
    """session_state에 유저 정보 적용."""
    st.session_state["user"] = {
        "id":           user["id"],
        "username":     user["username"],
        "role":         user["role"],
        "totp_enabled": bool(user["totp_enabled"]),
    }
    if not st.session_state.get("page") or st.session_state["page"] == "login":
        if user["role"] == "admin" and not user["totp_enabled"]:
            st.session_state["page"] = "admin"
        else:
            st.session_state["page"] = "dashboard"
