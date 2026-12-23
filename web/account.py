"""
web/account.py — 로그인·가입·OTP 재등록·로그아웃·내 계정
"""

import logging
import sqlite3

import anthropic
from fastapi import APIRouter, Depends, HTTPException, Request

from core import login as flow
from core.advisor.claude_client import MODEL
from core.auth import generate_totp_secret, verify_otp
from core.models import (
    USERNAME_RE, create_user, delete_session_token, get_all_laws, get_user_api_keys, get_user_by_username,
    has_enrol_code, update_user_api_keys, update_user_totp,
)
from core.rag.collector import fetch_law_xml
from web.common import (
    COOKIE, any_user, current_user, form_data, qr_data_uri, redirect, render, require_user, seal, sign_in,
    unseal,
)

logger = logging.getLogger(__name__)
router = APIRouter()

_EXPIRED = "시간이 지났습니다. 처음부터 다시 해 주세요."
_WRONG_CODE = "OTP 코드가 올바르지 않습니다. 앱의 시간 동기화를 확인하고 다시 시도하세요."
_KEYS = {"law": "law_api_key", "llm": "llm_api_key"}


# ── 로그인 ────────────────────────────────────────────────────────────────────

def _login_view(request: Request, error: str = "", username: str = ""):
    return render(request, "login.html", error=error, username=username, setup=flow.admin_needs_setup())


@router.get("/login")
def login_page(request: Request, user=Depends(current_user)):
    return redirect("/advice") if user else _login_view(request)


@router.post("/login")
def do_login(request: Request, data=Depends(form_data)):
    username = data.get("username", "")
    user, error = flow.login(username, data.get("otp", ""))
    return sign_in(request, user["id"]) if user else _login_view(request, error, username)


@router.post("/setup-admin")
def setup_admin(request: Request, data=Depends(form_data)):
    user, error = flow.setup_admin(data.get("setup_token", ""))
    return sign_in(request, user["id"], "/account/otp") if user else _login_view(request, error)


@router.post("/logout")
def logout(request: Request):
    if token := request.cookies.get(COOKIE):
        delete_session_token(token)
    response = redirect("/login", "logged_out")
    response.delete_cookie(COOKIE)
    return response


# ── 가입 ──────────────────────────────────────────────────────────────────────

def _signup_view(request: Request, error: str = "", **context):
    return render(request, "signup.html", error=error, **context)


def _signup_step2(request: Request, username: str, secret: str, state: str, error: str = ""):
    return _signup_view(request, error, username=username, secret=secret, state=state,
                        qr=qr_data_uri(username, secret))


@router.get("/signup")
def signup_page(request: Request):
    return _signup_view(request)


@router.post("/signup")
def signup(request: Request, data=Depends(form_data)):
    username = data.get("username", "").strip()
    if not USERNAME_RE.fullmatch(username):
        return _signup_view(request, "아이디는 영문·숫자·밑줄 3~32자여야 합니다.")
    if get_user_by_username(username):
        return _signup_view(request, "이미 사용 중인 아이디입니다.")
    secret = generate_totp_secret()
    return _signup_step2(request, username, secret, seal("signup", username=username, secret=secret))


@router.post("/signup/confirm")
def signup_confirm(request: Request, data=Depends(form_data)):
    state = unseal(data.get("state", ""), "signup")
    if not state:
        return _signup_view(request, _EXPIRED)
    if not verify_otp(state["secret"], data.get("code", "")):
        return _signup_step2(request, state["username"], state["secret"], data["state"], _WRONG_CODE)
    try:
        create_user(state["username"], state["secret"])
    except sqlite3.IntegrityError:
        return _signup_view(request, "이미 사용 중인 아이디입니다.")
    return redirect("/login", "signed_up")


# ── OTP 재등록 (관리자가 초기화한 계정) ───────────────────────────────────────

def _reenrol_view(request: Request, error: str = "", **context):
    return render(request, "reenrol.html", error=error, **context)


def _reenrol_step2(request: Request, username: str, secret: str, state: str, error: str = ""):
    return _reenrol_view(request, error, username=username, secret=secret, state=state,
                         qr=qr_data_uri(username, secret))


@router.get("/reenrol")
def reenrol_page(request: Request):
    return _reenrol_view(request)


@router.post("/reenrol")
def reenrol(request: Request, data=Depends(form_data)):
    username, code = data.get("username", "").strip(), data.get("code", "").strip()
    ok, error = flow.check_enrol_code(username, code)
    if not ok:
        return _reenrol_view(request, error)
    secret = generate_totp_secret()
    state = seal("reenrol", username=username, code=code, secret=secret)
    return _reenrol_step2(request, username, secret, state)


@router.post("/reenrol/confirm")
def reenrol_confirm(request: Request, data=Depends(form_data)):
    state = unseal(data.get("state", ""), "reenrol")
    if not state:
        return _reenrol_view(request, _EXPIRED)
    if not verify_otp(state["secret"], data.get("code", "")):
        return _reenrol_step2(request, state["username"], state["secret"], data["state"], _WRONG_CODE)
    # 그 사이 만료됐거나 다른 곳에서 이미 쓴 코드면 저장하지 않는다
    if not has_enrol_code(state["username"], state["code"]):
        return _reenrol_view(request, "재등록 코드가 만료됐습니다. 관리자에게 다시 요청하세요.")
    update_user_totp(state["username"], state["secret"], 1)
    return redirect("/login", "reenrolled")


# ── 내 계정 ───────────────────────────────────────────────────────────────────

def _mask(value: str, head: int, tail: int) -> str:
    if not value:
        return ""
    return f"{value[:head]}••••{value[-tail:]}" if len(value) > head + tail else "••••"


def _account_view(request: Request, user: dict, error: str = "", check: tuple | None = None):
    keys = get_user_api_keys(user["id"])
    return render(request, "account.html", error=error, check=check,
                  law_key=_mask(keys["law_api_key"], 4, 2), llm_key=_mask(keys["llm_api_key"], 8, 4))


@router.get("/account")
def account_page(request: Request, user=Depends(require_user)):
    return _account_view(request, user)


def _column(kind: str) -> str:
    if kind not in _KEYS:
        raise HTTPException(404)
    return _KEYS[kind]


@router.post("/account/keys/{kind}")
def save_key(kind: str, request: Request, user=Depends(require_user), data=Depends(form_data)):
    column, value = _column(kind), data.get("value", "").strip()
    if not value:
        return _account_view(request, user, "API 키를 입력하세요.")
    if kind == "llm" and not value.startswith("sk-"):
        return _account_view(request, user, "Claude API 키 형식이 아닙니다. sk-ant-로 시작하는 키를 넣으세요.")
    update_user_api_keys(user["id"], **{column: value})
    return redirect("/account", "key_saved")


@router.post("/account/keys/{kind}/delete")
def delete_key(kind: str, user=Depends(require_user)):
    update_user_api_keys(user["id"], **{_column(kind): ""})
    return redirect("/account", "key_deleted")


@router.post("/account/keys/{kind}/check")
def check_key(kind: str, request: Request, user=Depends(require_user)):
    """저장된 키로 실제 서비스를 한 번 불러 본다 (토큰을 쓰지 않는 요청)."""
    key = get_user_api_keys(user["id"])[_column(kind)]
    if not key:
        return _account_view(request, user, "저장된 키가 없습니다.")
    try:
        if kind == "llm":
            anthropic.Anthropic(api_key=key, max_retries=0, timeout=15).models.retrieve(MODEL)
        else:
            laws = get_all_laws(active_only=True)
            fetch_law_xml(laws[0].mst_id if laws else "270351", key)
    except anthropic.AuthenticationError:
        return _account_view(request, user, check=("error", "Claude API가 이 키를 거부했습니다."))
    except anthropic.APIError as e:
        logger.warning("Claude 키 확인 실패: %s", e)
        return _account_view(request, user, check=("error", "Claude API에 확인하지 못했습니다. 잠시 후 다시 시도하세요."))
    except ValueError as e:
        return _account_view(request, user, check=("error", str(e)))
    name = "Claude" if kind == "llm" else "국가법령"
    return _account_view(request, user, check=("ok", f"{name} API에 연결됐습니다."))


def _otp_view(request: Request, user: dict, secret: str, state: str, error: str = ""):
    return render(request, "account_otp.html", error=error, secret=secret, state=state,
                  qr=qr_data_uri(user["username"], secret))


@router.get("/account/otp")
def otp_page(request: Request, user=Depends(any_user)):
    secret = generate_totp_secret()
    return _otp_view(request, user, secret, seal("otp", uid=user["id"], secret=secret))


@router.post("/account/otp")
def otp_change(request: Request, user=Depends(any_user), data=Depends(form_data)):
    state = unseal(data.get("state", ""), "otp")
    if not state or state["uid"] != user["id"]:
        return redirect("/account/otp")
    secret = state["secret"]
    if not verify_otp(secret, data.get("code", "")):
        return _otp_view(request, user, secret, data["state"], _WRONG_CODE)
    if user["totp_enabled"]:  # 이미 쓰는 OTP를 바꿀 때는 지금 코드도 확인한다
        ok, error = flow.confirm_current_otp(user["username"], data.get("current", ""))
        if not ok:
            return _otp_view(request, user, secret, data["state"], error)
    update_user_totp(user["username"], secret, 1)
    return redirect("/account", "otp_changed")
