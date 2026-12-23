"""
core/auth.py — Passwordless TOTP 인증

제공 함수:
- generate_totp_secret()      TOTP 시크릿 생성
- generate_qr_code()          QR 코드 PNG 바이트 생성
- verify_otp()                OTP 검증
- ensure_admin_exists()       최초 실행 시 admin 계정 생성
- admin_setup_token()         admin 최초 로그인용 설정 토큰
"""

import io
import os
import secrets
import time
import pyotp
import qrcode
from qrcode.image.pil import PilImage

ISSUER = "한국 법 자문 서비스"

_generated_setup_token = ""
_started = False


def admin_setup_token() -> str:
    """ADMIN_SETUP_TOKEN. 없으면 프로세스마다 한 번 생성해 서버 로그에만 출력."""
    global _generated_setup_token
    configured = os.environ.get("ADMIN_SETUP_TOKEN", "").strip()
    if configured:
        return configured
    if not _generated_setup_token:
        _generated_setup_token = secrets.token_urlsafe(16)
        print(f"[auth] admin 최초 로그인 설정 토큰: {_generated_setup_token}", flush=True)
    return _generated_setup_token


def generate_totp_secret() -> str:
    return pyotp.random_base32()


def generate_qr_code(username: str, secret: str) -> bytes:
    """otpauth:// URI → QR 코드 PNG 바이트"""
    uri = pyotp.totp.TOTP(secret).provisioning_uri(
        name=username,
        issuer_name=ISSUER,
    )
    img = qrcode.make(uri, image_factory=PilImage)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def otp_step(secret: str, otp_code: str) -> int | None:
    """코드가 맞으면 해당 30초 구간 번호(±30초 오차 허용), 아니면 None."""
    if not secret:  # 복호화 실패 등. 빈 키의 코드는 누구나 계산할 수 있다 (pyotp 2.9는 허용)
        return None
    try:
        totp = pyotp.TOTP(secret)
        now = int(time.time()) // totp.interval
        for step in (now - 1, now, now + 1):
            if pyotp.utils.strings_equal(otp_code.strip(), totp.generate_otp(step)):
                return step
    except Exception:
        pass
    return None


def verify_otp(secret: str, otp_code: str) -> bool:
    return otp_step(secret, otp_code) is not None


def ensure_admin_exists() -> None:
    """users 테이블에 admin 계정이 없으면 기본 계정 생성 (totp_enabled=0)"""
    global _started
    from core.db import get_conn
    first_run, _started = not _started, True
    with get_conn() as conn:
        admin = conn.execute(
            "SELECT totp_enabled FROM users WHERE username = 'admin'"
        ).fetchone()
        if not admin:
            conn.execute(
                """
                INSERT INTO users (username, role, status, totp_secret, totp_enabled)
                VALUES ('admin', 'admin', 'active', NULL, 0)
                """
            )
            print("[auth] admin 계정 생성 완료 (OTP 미등록 상태)")
        if not admin or not admin["totp_enabled"]:
            if first_run:  # 토큰 도입 전에 발급된 admin 세션은 신뢰하지 않는다
                conn.execute(
                    "DELETE FROM sessions WHERE user_id = (SELECT id FROM users WHERE username = 'admin')"
                )
            admin_setup_token()
