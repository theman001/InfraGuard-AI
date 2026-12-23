"""
web/common.py — 화면 공용: 템플릿 렌더, 세션 쿠키, 권한 확인, 화면 사이에 넘기는 값
"""

import base64
import json
import os
import time
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt
from markupsafe import Markup

from core.auth import generate_qr_code
from core.crypto import decrypt_key, encrypt_key
from core.login import SESSION_DAYS, start_session
from core.models import get_all_users, get_session_user

COOKIE = "infraguard_session"
HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")

# 리다이렉트 뒤에 보여줄 알림. 주소에는 코드만 싣는다 (임의 문구를 화면에 띄울 수 없게).
MESSAGES = {
    "logged_out": ("ok", "로그아웃했습니다."),
    "signed_up": ("ok", "가입을 신청했습니다. 관리자가 승인하면 로그인할 수 있습니다."),
    "reenrolled": ("ok", "OTP를 등록했습니다. 로그인하세요."),
    "otp_changed": ("ok", "OTP를 다시 등록했습니다."),
    "key_saved": ("ok", "API 키를 저장했습니다."),
    "key_deleted": ("ok", "API 키를 삭제했습니다."),
    "user_changed": ("ok", "계정을 변경했습니다."),
    "user_deleted": ("ok", "계정을 삭제했습니다."),
    "advice_done": ("ok", "자문을 만들어 기록에 저장했습니다."),
    "template_deleted": ("ok", "템플릿을 삭제했습니다."),
    "report_deleted": ("ok", "기록을 삭제했습니다."),
    "law_added": ("ok", "법령을 추가했습니다. '법령 수집'을 실행하면 검색에 반영됩니다."),
    "law_saved": ("ok", "법령을 저장했습니다."),
    "law_deleted": ("ok", "법령과 저장된 조문을 삭제했습니다."),
}

# 마크다운은 자문 결론에만 쓴다. 원시 HTML·이미지는 그리지 않는다 (취소선도 없어 "1~3년"이 그대로 남는다).
_markdown = MarkdownIt("commonmark", {"html": False}).enable("table").disable("image")


def _link_open(renderer, tokens, idx, options, env):
    tokens[idx].attrSet("target", "_blank")
    tokens[idx].attrSet("rel", "noopener noreferrer")
    return renderer.renderToken(tokens, idx, options, env)


_markdown.add_render_rule("link_open", _link_open)
templates.env.filters["markdown"] = lambda text: Markup(_markdown.render(text or ""))


def render(request: Request, template_file: str, status: int = 200, **context):
    user = getattr(request.state, "user", None)
    code = request.query_params.get("m", "")
    context.update(user=user, message=MESSAGES.get(code), clear_drafts=code in ("logged_out", "advice_done"))
    if user and user["role"] == "admin":
        context["pending_users"] = sum(u["status"] == "pending" for u in get_all_users())
    return templates.TemplateResponse(request, template_file, context, status_code=status)


def redirect(url: str, message: str = "") -> RedirectResponse:
    if message:
        url += f"{'&' if '?' in url else '?'}m={message}"
    return RedirectResponse(url, status_code=303)


# ── 세션 ──────────────────────────────────────────────────────────────────────

def _is_https(request: Request) -> bool:
    return (os.environ.get("COOKIE_SECURE") == "1" or request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https")


def sign_in(request: Request, user_id: int, url: str = "/advice") -> RedirectResponse:
    response = redirect(url)
    response.set_cookie(COOKIE, start_session(user_id), max_age=SESSION_DAYS * 86400,
                        httponly=True, samesite="lax", secure=_is_https(request))
    return response


def current_user(request: Request) -> dict | None:
    """요청마다 DB에서 상태·역할·만료를 다시 확인한다."""
    token = request.cookies.get(COOKIE)
    request.state.user = get_session_user(token) if token else None
    return request.state.user


def any_user(request: Request) -> dict:
    """로그인만 확인한다 (OTP를 아직 등록하지 않은 admin 포함)."""
    if user := current_user(request):
        return user
    raise HTTPException(303, headers={"Location": "/login"})


def require_user(request: Request) -> dict:
    user = any_user(request)
    if user["role"] == "admin" and not user["totp_enabled"]:
        raise HTTPException(303, headers={"Location": "/account/otp"})
    return user


def require_admin(request: Request) -> dict:
    user = require_user(request)
    if user["role"] != "admin":
        raise HTTPException(403)
    return user


async def form_data(request: Request):
    return await request.form()


# ── 화면 두 단계 사이에 넘기는 값 (가입·OTP 등록) ─────────────────────────────
# 서버에 상태를 두지 않고 Fernet 암호문으로 hidden 필드에 싣는다. 고칠 수 없고 15분 뒤 만료된다.

def seal(kind: str, **data) -> str:
    return encrypt_key(json.dumps({**data, "kind": kind, "exp": time.time() + 900}))


def unseal(state: str, kind: str) -> dict | None:
    try:
        data = json.loads(decrypt_key(state))
    except ValueError:
        return None
    return data if data.get("kind") == kind and data["exp"] > time.time() else None


def qr_data_uri(account: str, secret: str) -> str:
    return "data:image/png;base64," + base64.b64encode(generate_qr_code(account, secret)).decode()
