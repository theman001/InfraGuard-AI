"""
test/test_accounts.py — 계정·화면 결함 회귀 검사 (REVIEW.md S11·S12·S15, A12)

test_critical.py의 환경(임시 DB·Chroma, 임베딩 대역)을 그대로 쓴다.
실행: python -B test/test_accounts.py
"""

import json
import os
import time
import types

from test_critical import (  # noqa: I001 — 먼저 import해야 환경이 설정된다
    alerts, enrol_otp, field, fresh_db, new_visitor, otp_login, run_tests, shown_secret, who,
)
from test_security import make_user, signed_in, try_login, wrong_code

import pyotp


def stored_secret(username: str) -> str:
    from core import models
    return models.get_user_by_username(username)["totp_secret"]


def next_code(secret: str) -> str:
    """다음 30초 구간의 코드 (로그인에 쓴 코드는 재사용이 막힌다)."""
    return pyotp.TOTP(secret).at(int(time.time()) + 30)


# ── S11: OTP 재등록·쿠키 ──────────────────────────────────────────────────────

def _reregister(role: str) -> None:
    fresh_db()
    _, secret = make_user("alice", role)
    v = new_visitor()
    otp_login(v, "alice", secret)
    page = v.get("/account/otp")
    new = shown_secret(page)
    form = {"state": field(page, "state"), "code": pyotp.TOTP(new).now()}
    v.post("/account/otp", data=form)
    assert stored_secret("alice") == secret, "현재 코드 없이 OTP가 교체됨"
    v.post("/account/otp", data={**form, "current": wrong_code(secret)})
    assert stored_secret("alice") == secret, "틀린 현재 코드로 OTP가 교체됨"
    v.post("/account/otp", data={**form, "current": next_code(secret)})
    assert stored_secret("alice") == new, "올바른 현재 코드로도 교체가 안 됨"


def test_reregistering_otp_needs_the_current_code():
    _reregister("user")


def test_admin_reregistering_own_otp_needs_the_current_code():
    _reregister("admin")


def test_one_users_otp_setup_cannot_be_applied_to_another():
    fresh_db()
    _, mallory = signed_in("mallory")
    page = mallory.get("/account/otp")
    _, secret = make_user("alice")
    alice = new_visitor()
    otp_login(alice, "alice", secret)
    alice.post("/account/otp", data={"state": field(page, "state"), "current": next_code(secret),
                                     "code": pyotp.TOTP(shown_secret(page)).now()})
    assert stored_secret("alice") == secret, "남이 만든 OTP 설정이 내 계정에 적용됨"


def test_session_cookie_is_secure_behind_https():
    fresh_db()
    _, secret = make_user("alice")
    now = int(time.time())
    codes = iter([pyotp.TOTP(secret).at(now - 30), pyotp.TOTP(secret).at(now)])

    def cookie(**headers) -> str:
        page = new_visitor().post("/login", data={"username": "alice", "otp": next(codes)}, headers=headers,
                                  follow_redirects=False)
        return page.headers["set-cookie"].lower()

    assert "secure" in cookie(**{"X-Forwarded-Proto": "https"}), "TLS 프록시 뒤에서 Secure가 없음"
    os.environ["COOKIE_SECURE"] = "1"
    try:
        assert "secure" in cookie(), "COOKIE_SECURE=1인데 Secure가 없음"
    finally:
        del os.environ["COOKIE_SECURE"]


# ── S12: 마크업 주입 ──────────────────────────────────────────────────────────

def test_new_usernames_are_restricted():
    fresh_db()
    from core import models
    for name in ("<img src=x>", "a b", "![x](http://e)", "ab", "x" * 33, "한글이름"):
        page = new_visitor().post("/signup", data={"username": name})
        assert not field(page, "state"), f"허용됨: {name!r}"
    try:
        models.create_user("<b>x</b>", pyotp.random_base32())
    except ValueError:
        return
    raise AssertionError("models.create_user가 마크업 아이디를 받음")


def test_old_usernames_are_not_rendered_as_markup():
    fresh_db()
    from core.db import get_conn
    _, v = signed_in("boss", "admin")
    with get_conn() as conn:  # 제한 도입 전에 만들어진 계정
        conn.execute("INSERT INTO users (username) VALUES ('<img src=x onerror=a>')")
        conn.execute("INSERT INTO users (username) VALUES ('\"><script>a</script>')")
    page = v.get("/admin/users").text
    assert "<img src=x" not in page and "<script>a" not in page, "아이디가 마크업으로 렌더됨"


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
    from web import account
    _, secret = make_user("alice")

    def boom(user_id):
        raise RuntimeError("secret-internal-detail")

    v = new_visitor(raise_server_exceptions=False)
    otp_login(v, "alice", secret)
    real, account.get_user_api_keys = account.get_user_api_keys, boom
    try:
        page = v.get("/account")
    finally:
        account.get_user_api_keys = real
    assert page.status_code == 500
    assert "Traceback" not in page.text and "secret-internal-detail" not in page.text, "내부 오류가 화면에 노출됨"


def test_saved_api_keys_never_return_to_the_browser():
    fresh_db()
    from core import models
    user, v = signed_in()
    v.post("/account/keys/llm", data={"value": "sk-ant-api03-VERYSECRETMIDDLE-wxyz"})
    v.post("/account/keys/law", data={"value": "lawsecretvalue"})
    page = v.get("/account").text
    assert "VERYSECRETMIDDLE" not in page and "lawsecretvalue" not in page
    assert "wxyz" in page, "등록된 키를 알아볼 표시가 없음"
    bad = v.post("/account/keys/llm", data={"value": "not-a-key"})
    assert alerts(bad), "형식이 틀린 키를 조용히 받음"
    assert models.get_user_api_keys(user["id"])["llm_api_key"].startswith("sk-ant")
    v.post("/account/keys/llm/delete")
    assert models.get_user_api_keys(user["id"])["llm_api_key"] == ""


def test_key_check_reports_the_result():
    fresh_db()
    from web import account
    _, v = signed_in()
    v.post("/account/keys/llm", data={"value": "sk-ant-test-key"})
    answers = iter([None, account.anthropic.AuthenticationError.__new__(account.anthropic.AuthenticationError)])

    class FakeClaude:
        def __init__(self, **kwargs):
            self.models = self

        def retrieve(self, model):
            if failure := next(answers):
                raise failure

    real, account.anthropic.Anthropic = account.anthropic.Anthropic, FakeClaude
    try:
        assert alerts(v.post("/account/keys/llm/check"), "ok")
        assert "거부" in alerts(v.post("/account/keys/llm/check"))[0]
    finally:
        account.anthropic.Anthropic = real


# ── A12: OTP 초기화 후 재등록 ─────────────────────────────────────────────────

def reenrol(username: str, code: str):
    v = new_visitor()
    return v, v.post("/reenrol", data={"username": username, "code": code})


def test_admin_reset_issues_a_code_that_lets_the_user_enrol_again():
    fresh_db()
    _, admin = signed_in("boss", "admin")
    alice, old = make_user("alice")
    shown = admin.post(f"/admin/users/{alice['id']}/reset-otp").text
    assert "<code data-enrol-code>" in shown, "재등록 코드가 화면에 없음"
    code = shown.split("<code data-enrol-code>")[1].split("</code>")[0]
    assert code not in admin.get("/admin/users").text, "코드가 화면을 옮겨도 남음"

    assert not field(reenrol("alice", "wrong-code")[1], "state")
    v, page = reenrol("alice", code)
    new = enrol_otp(v, page, "/reenrol/confirm")
    assert stored_secret("alice") == new and new != old
    assert who(try_login("alice", next_code(new))[0]), "재등록 후 로그인 실패"
    assert not field(reenrol("alice", code)[1], "state"), "코드를 다시 쓸 수 있음"


def test_reenrol_code_expires_and_guessing_is_limited():
    fresh_db()
    from core import models
    from core.db import get_conn
    alice, _ = make_user("alice")
    code = models.reset_user_otp(alice["id"])
    with get_conn() as conn:
        conn.execute("UPDATE users SET enrol_expires = ?", (int(time.time()) - 1,))
    assert not field(reenrol("alice", code)[1], "state"), "만료된 코드가 통과"
    code = models.reset_user_otp(alice["id"])
    for _ in range(6):
        _, page = reenrol("alice", "nope")
    assert "너무 많" in alerts(page)[0], "코드 추측 제한이 없음"
    assert not field(reenrol("alice", code)[1], "state")


if __name__ == "__main__":
    run_tests(globals())
