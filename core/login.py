"""
core/login.py — 로그인 흐름 (시도 제한 → OTP → 상태 확인 → 세션 발급)

세션 토큰은 여기서 만들고 DB에는 해시만 둔다. 쿠키로 내려 주는 일은 web/이 한다.
실패 문구는 계정 존재 여부와 무관하게 같고, 계정 상태는 OTP를 통과한 본인에게만 알려준다.
"""

import secrets
from datetime import datetime, timedelta

from core.auth import admin_setup_token, otp_step
from core.models import (
    clear_login_attempts, consume_otp_step, create_session_token, get_user_by_username,
    has_enrol_code, register_login_attempt,
)

SESSION_DAYS = 7
BAD_LOGIN = "아이디 또는 OTP 코드가 올바르지 않습니다. 한 번 사용한 코드는 다시 쓸 수 없습니다."
_SETUP_KEY = "#setup"  # 아이디에 쓸 수 없는 글자라 실제 계정의 시도 제한과 겹치지 않는다


def start_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    expires = datetime.now() + timedelta(days=SESSION_DAYS)
    create_session_token(user_id, token, expires.strftime("%Y-%m-%d %H:%M:%S"))
    return token


def too_many_attempts(key: str) -> str:
    """시도를 기록하고, 잠겨 있으면 안내 문구를 반환한다 (로그인·재등록·OTP 교체·설정 토큰 공용)."""
    wait = register_login_attempt(key)
    return f"시도가 너무 많습니다. 약 {(wait + 59) // 60}분 뒤에 다시 시도하세요." if wait else ""


def login(username: str, otp_code: str) -> tuple[dict | None, str]:
    """성공하면 (사용자, ""), 실패하면 (None, 안내 문구)."""
    username = username.strip()
    if not username or not otp_code.strip():
        return None, "아이디와 OTP 코드를 입력하세요."
    if blocked := too_many_attempts(username):
        return None, blocked

    user = get_user_by_username(username)
    step = otp_step(user["totp_secret"], otp_code) if user and user["totp_enabled"] else None
    if step is None:
        return None, BAD_LOGIN
    if user["status"] != "active":
        clear_login_attempts(username)
        if user["status"] == "pending":
            return None, "관리자 승인 대기 중인 계정입니다."
        return None, "정지된 계정입니다. 관리자에게 문의하세요."
    if not consume_otp_step(user["id"], step):
        return None, BAD_LOGIN
    clear_login_attempts(username)
    return user, ""


def admin_needs_setup() -> bool:
    admin = get_user_by_username("admin")
    return bool(admin and not admin["totp_enabled"])


def setup_admin(token: str) -> tuple[dict | None, str]:
    """OTP를 아직 등록하지 않은 admin만, 서버의 설정 토큰으로 OTP 없이 들여보낸다."""
    user = get_user_by_username("admin")
    if not user or user["totp_enabled"]:
        return None, "이미 OTP가 등록돼 있습니다. OTP 코드로 로그인하세요."
    if user["status"] == "suspended":
        return None, "정지된 계정입니다."
    if blocked := too_many_attempts(_SETUP_KEY):
        return None, blocked
    if not secrets.compare_digest(token.strip().encode(), admin_setup_token().encode()):
        return None, "설정 토큰이 올바르지 않습니다. 서버 로그를 확인하세요."
    clear_login_attempts(_SETUP_KEY)
    return user, ""


def confirm_current_otp(username: str, otp_code: str) -> tuple[bool, str]:
    """OTP를 바꾸기 전에 지금 쓰는 OTP를 확인한다."""
    if blocked := too_many_attempts(username):
        return False, blocked
    user = get_user_by_username(username)
    step = otp_step(user["totp_secret"], otp_code) if user else None
    if step is None or not consume_otp_step(user["id"], step):
        return False, "현재 OTP 코드가 올바르지 않습니다. 한 번 사용한 코드는 다시 쓸 수 없습니다."
    clear_login_attempts(username)
    return True, ""


def check_enrol_code(username: str, code: str) -> tuple[bool, str]:
    """관리자가 OTP를 초기화하며 발급한 재등록 코드 확인."""
    if blocked := too_many_attempts(username):
        return False, blocked
    if not has_enrol_code(username, code.strip()):
        return False, "아이디 또는 재등록 코드가 올바르지 않거나 만료됐습니다."
    clear_login_attempts(username)
    return True, ""
