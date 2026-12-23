"""
test/test_accounts.py — 계정·화면 결함 회귀 검사 (REVIEW.md S11·S12·S15, A12)

test_critical.py의 환경(임시 DB·Chroma, 임베딩 대역)을 그대로 쓴다.
실행: python -B test/test_accounts.py
"""

import json
import os
import re
import time
import tomllib
import types

from test_critical import (  # noqa: I001 — 먼저 import해야 환경이 설정된다
    ROOT, fresh_db, new_visitor, otp_login, run_tests,
)
from test_security import make_user, try_login, wrong_code

import pyotp


def stored_secret(username: str) -> str:
    from core import models
    return models.get_user_by_username(username)["totp_secret"]


def next_code(secret: str) -> str:
    """다음 30초 구간의 코드 (로그인에 쓴 코드는 재사용이 막힌다)."""
    return pyotp.TOTP(secret).at(int(time.time()) + 30)


def page_of(at, username: str, secret: str, page: str):
    otp_login(at, username, secret)
    at.session_state["page"] = page
    at.run()
    return at


def texts(at) -> str:
    """화면에 마크다운·HTML로 렌더되는 문자열."""
    return "\n".join(str(e.value) for kind in (at.markdown, at.caption, at.warning, at.info, at.error)
                     for e in kind)


# ── S11: OTP 재등록·쿠키 ──────────────────────────────────────────────────────

def test_reregistering_otp_needs_the_current_code():
    fresh_db()
    _, secret = make_user("alice")
    at = page_of(new_visitor(), "alice", secret, "mypage")
    at.button(key="btn_otp_start").click().run()
    new = at.session_state["mypage_otp_secret"]
    at.text_input(key="mypage_otp_code").input(pyotp.TOTP(new).now())
    at.button(key="btn_otp_done").click().run()
    assert stored_secret("alice") == secret, "현재 코드 없이 OTP가 교체됨"
    at.text_input(key="mypage_otp_current").input(wrong_code(secret))
    at.button(key="btn_otp_done").click().run()
    assert stored_secret("alice") == secret, "틀린 현재 코드로 OTP가 교체됨"
    at.text_input(key="mypage_otp_current").input(next_code(secret))
    at.button(key="btn_otp_done").click().run()
    assert stored_secret("alice") == new, "올바른 현재 코드로도 교체가 안 됨"


def test_admin_reregistering_own_otp_needs_the_current_code():
    fresh_db()
    _, secret = make_user("boss", "admin")
    at = page_of(new_visitor(), "boss", secret, "admin")
    at.button(key="btn_otp_reregister").click().run()
    new = at.session_state["admin_otp_secret"]
    at.text_input(key="admin_otp_input").input(pyotp.TOTP(new).now())
    at.button(key="btn_admin_otp_done").click().run()
    assert stored_secret("boss") == secret, "현재 코드 없이 관리자 OTP가 교체됨"


def test_session_cookie_is_secure_behind_https():
    fresh_db()
    import extra_streamlit_components as stx
    _, secret = make_user("alice")
    seen = []
    real = stx.CookieManager.set
    stx.CookieManager.set = lambda self, name, val, **kwargs: seen.append(kwargs)
    os.environ["COOKIE_SECURE"] = "1"
    try:
        otp_login(new_visitor(), "alice", secret)
    finally:
        stx.CookieManager.set = real
        del os.environ["COOKIE_SECURE"]
    assert seen and seen[-1].get("secure") is True, f"Secure 속성 없음: {seen[-1:]}"


# ── S12: 마크업 주입 ──────────────────────────────────────────────────────────

def test_new_usernames_are_restricted():
    fresh_db()
    from core import models
    for name in ("<img src=x>", "a b", "![x](http://e)", "ab", "x" * 33, "한글이름"):
        at = new_visitor()
        at.text_input(key="reg_username").input(name)
        at.button(key="btn_reg_next").click().run()
        assert "register_secret" not in at.session_state, f"허용됨: {name!r}"
    try:
        models.create_user("<b>x</b>", pyotp.random_base32())
    except ValueError:
        return
    raise AssertionError("models.create_user가 마크업 아이디를 받음")


def test_old_usernames_are_not_rendered_as_markup():
    fresh_db()
    from core.db import get_conn
    _, secret = make_user("boss", "admin")
    with get_conn() as conn:  # 제한 도입 전에 만들어진 계정
        conn.execute("INSERT INTO users (username) VALUES ('<img src=x onerror=a>')")
        conn.execute("INSERT INTO users (username) VALUES ('![x](http://evil.test/p)')")
    at = page_of(new_visitor(), "boss", secret, "admin")
    shown = texts(at)
    assert not re.search(r"(?<!\\)<img", shown) and not re.search(r"(?<!\\)!\[x\]", shown), \
        "아이디가 마크업으로 렌더됨"


def test_images_are_removed_from_model_answers():
    from core.advisor import claude_client as cc
    ns = types.SimpleNamespace
    answer = {key: [] for key in cc._REQUIRED_KEYS}
    answer["summary"] = "요약 ![a](https://evil.test/?q=비밀)"
    answer["conclusion"] = "결론 ![b][1]\n\n[1]: https://evil.test/x \\![c](https://evil.test/c)"
    answer["gray_areas"] = ["![d](https://evil.test/d)"]

    class FakeClient:
        def __init__(self, **kwargs):
            self.messages = self.beta = self

        def create(self, **kwargs):
            return ns(stop_reason="end_turn", usage=None,
                      content=[ns(type="text", text=json.dumps(answer, ensure_ascii=False))])

    real, cc.anthropic.Anthropic = cc.anthropic.Anthropic, FakeClient
    try:
        result = cc.generate_advisory(None, "", "q", [], claude_api_key="k")
    finally:
        cc.anthropic.Anthropic = real
    assert "![" not in json.dumps(result, ensure_ascii=False), result


# ── S15: 오류 상세 ────────────────────────────────────────────────────────────

def test_errors_do_not_show_tracebacks():
    fresh_db()
    from app.pages import mypage
    _, secret = make_user("alice")

    def boom(user_id):
        raise RuntimeError("secret-internal-detail")

    real, mypage.get_user_api_keys = mypage.get_user_api_keys, boom
    try:
        at = page_of(new_visitor(), "alice", secret, "mypage")
    finally:
        mypage.get_user_api_keys = real
    shown = texts(at) + "".join(str(c.value) for c in at.code)
    assert "Traceback" not in shown and "secret-internal-detail" not in shown, "내부 오류가 화면에 노출됨"
    config = tomllib.loads((ROOT / ".streamlit" / "config.toml").read_text(encoding="utf-8"))
    assert config["client"].get("showErrorDetails") == "none", "처리 안 된 예외가 브라우저에 표시됨"


# ── A12: OTP 초기화 후 재등록 ─────────────────────────────────────────────────

def reenrol(username: str, code: str):
    at = new_visitor()
    at.text_input(key="reenrol_username").input(username)
    at.text_input(key="reenrol_code").input(code)
    at.button(key="btn_reenrol_next").click().run()
    return at


def test_admin_reset_issues_a_code_that_lets_the_user_enrol_again():
    fresh_db()
    _, boss = make_user("boss", "admin")
    alice, old = make_user("alice")
    admin = page_of(new_visitor(), "boss", boss, "admin")
    admin.button(key=f"otp_reset_{alice['id']}").click().run()
    admin.button(key=f"otp_yes_{alice['id']}").click().run()
    assert admin.code, "재등록 코드가 화면에 없음"
    code = admin.code[0].value

    assert "reenrol_secret" not in reenrol("alice", "wrong-code").session_state
    at = reenrol("alice", code)
    new = at.session_state["reenrol_secret"]
    at.text_input(key="reenrol_otp").input(pyotp.TOTP(new).now())
    at.button(key="btn_reenrol_done").click().run()
    assert stored_secret("alice") == new and new != old
    assert try_login("alice", next_code(new)).session_state["user"], "재등록 후 로그인 실패"
    assert "reenrol_secret" not in reenrol("alice", code).session_state, "코드를 다시 쓸 수 있음"


def test_reenrol_code_expires_and_guessing_is_limited():
    fresh_db()
    from core import models
    from core.db import get_conn
    alice, _ = make_user("alice")
    code = models.reset_user_otp(alice["id"])
    with get_conn() as conn:
        conn.execute("UPDATE users SET enrol_expires = ?", (int(time.time()) - 1,))
    assert "reenrol_secret" not in reenrol("alice", code).session_state, "만료된 코드가 통과"
    code = models.reset_user_otp(alice["id"])
    for _ in range(6):
        at = reenrol("alice", "nope")
    assert "너무 많" in at.error[0].value, "코드 추측 제한이 없음"
    assert "reenrol_secret" not in reenrol("alice", code).session_state


if __name__ == "__main__":
    run_tests(globals())
