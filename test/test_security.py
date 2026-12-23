"""
test/test_security.py — 높음 보안 결함 회귀 검사 (REVIEW.md S3~S8)

test_critical.py의 환경(임시 DB·Chroma, 임베딩 대역)을 그대로 쓴다.
실행: python -B test/test_security.py
"""

import importlib
import os
import time

from test_critical import (  # noqa: I001 — 먼저 import해야 환경이 설정된다
    COOKIE, ROOT, admin_first_login, alerts, fresh_db, new_visitor, otp_login, run_tests, tool_executor, who,
)

import pyotp


# ── 헬퍼 ──────────────────────────────────────────────────────────────────────

def make_user(name: str, role: str = "user") -> tuple[dict, str]:
    from core import models
    secret = pyotp.random_base32()
    user = models.create_user(name, secret)
    models.update_user_status(user["id"], "active")
    models.update_user_role(user["id"], role)
    return user, secret


def session_count() -> int:
    from core.db import get_conn
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]


def wrong_code(secret: str) -> str:
    from core.auth import verify_otp
    return next(c for c in ("000000", "111111", "222222", "333333") if not verify_otp(secret, c))


def try_login(username: str, code: str):
    """(방문자, 로그인 응답)"""
    v = new_visitor()
    return v, v.post("/login", data={"username": username, "otp": code})


def signed_in(name: str = "alice", role: str = "user"):
    user, secret = make_user(name, role)
    v = new_visitor()
    otp_login(v, name, secret)
    return user, v


# ── S3·S4: 로그아웃 ───────────────────────────────────────────────────────────

def test_logout_revokes_server_session():
    fresh_db()
    _, v = signed_in()
    assert session_count() == 1
    stolen = v.cookies.get(COOKIE)
    v.post("/logout")
    assert session_count() == 0, "로그아웃 후에도 서버 세션이 남음"
    v.cookies.set(COOKIE, stolen)
    assert who(v) is None, "복사해 둔 쿠키로 다시 들어옴"


def test_logout_leaves_nothing_for_the_next_user():
    fresh_db()
    _, v = signed_in()
    page = v.post("/logout")
    assert page.url.path == "/login" and COOKIE not in v.cookies
    assert "data-clear-drafts" in page.text, "브라우저에 남은 입력 초안을 지우지 않음"


def test_stale_cookie_does_not_crash_the_page():
    fresh_db()
    v = new_visitor()
    v.cookies.set(COOKIE, "revoked-token")
    page = v.get("/account")
    assert page.status_code == 200 and page.url.path == "/login"


# ── S5: 접속 중 세션에 반영 ───────────────────────────────────────────────────

def test_suspension_ends_the_live_session():
    fresh_db()
    from core import models
    user, v = signed_in()
    models.update_user_status(user["id"], "suspended")
    assert who(v) is None, "정지된 사용자가 계속 로그인 상태"
    models.update_user_status(user["id"], "active")
    assert session_count() == 0, "재활성화하면 옛 세션이 되살아남"


def test_demotion_removes_admin_panel_from_live_session():
    fresh_db()
    from core import models
    user, v = signed_in("boss", "admin")
    other, _ = make_user("bob")
    assert f"/admin/users/{other['id']}/role" in v.get("/admin/users").text
    models.update_user_role(user["id"], "user")
    assert v.get("/admin/users").status_code == 403, "강등 후에도 관리 기능이 보임"
    v.post(f"/admin/users/{other['id']}/role", data={"role": "admin"})
    assert models.get_user_by_username("bob")["role"] == "user", "강등 후에도 관리 기능이 실행됨"


def test_otp_reset_revokes_sessions():
    fresh_db()
    from core import models
    user, _ = make_user("alice")
    models.create_session_token(user["id"], "t1", "2099-01-01 00:00:00")
    models.reset_user_otp(user["id"])
    assert models.get_session_user("t1") is None, "OTP 초기화 후에도 기존 세션이 유효"


def test_another_visitor_does_not_end_the_admin_setup_session():
    fresh_db()
    from core.auth import admin_setup_token
    admin = new_visitor()
    admin_first_login(admin, admin_setup_token())
    new_visitor().get("/login")  # 다른 사람이 접속
    assert who(admin) == "admin", "OTP 등록 중인 admin이 튕김"


# ── S6: OTP 무차별 대입·재사용 ────────────────────────────────────────────────

def test_used_otp_code_is_rejected():
    fresh_db()
    _, secret = make_user("alice")
    code = pyotp.TOTP(secret).now()
    assert who(try_login("alice", code)[0])
    assert who(try_login("alice", code)[0]) is None, "같은 코드가 두 번 통과"


def test_repeated_failures_lock_the_account_for_a_while():
    fresh_db()
    from core.db import get_conn
    _, secret = make_user("alice")
    bad = wrong_code(secret)
    for _ in range(5):
        try_login("alice", bad)
    v, page = try_login("alice", pyotp.TOTP(secret).now())
    assert who(v) is None, "5회 실패 후에도 바로 로그인됨"
    assert "너무 많" in alerts(page)[0]
    with get_conn() as conn:
        conn.execute("UPDATE login_attempts SET locked_until = ?", (int(time.time()) - 1,))
    assert who(try_login("alice", pyotp.TOTP(secret).now())[0]), "잠금이 풀리지 않음"


def test_setup_token_guessing_is_limited():
    fresh_db()
    from core.auth import admin_setup_token
    for _ in range(5):
        admin_first_login(new_visitor(), "guess")
    v = new_visitor()
    page = admin_first_login(v, admin_setup_token())
    assert who(v) is None and "너무 많" in alerts(page)[0], "설정 토큰은 무한히 시도할 수 있음"


def test_login_errors_do_not_reveal_which_accounts_exist():
    fresh_db()
    from core import models
    _, secret = make_user("alice")
    no_otp, _ = make_user("carol")
    models.reset_user_otp(no_otp["id"])
    bad = wrong_code(secret)
    messages = {alerts(try_login(name, bad)[1])[0] for name in ("alice", "nobody", "carol")}
    assert len(messages) == 1, f"계정마다 다른 메시지: {messages}"


# ── 폼·쿠키로 바꾸면서 새로 필요한 방어 ───────────────────────────────────────

def test_post_without_matching_origin_is_refused():
    fresh_db()
    _, v = signed_in()
    token = v.cookies.get(COOKIE)
    for origin in (None, "http://evil.test", "http://testserver:81", "null"):
        attacker = new_visitor(origin)
        attacker.cookies.set(COOKIE, token)
        status = attacker.post("/logout").status_code
        assert status == 403 and session_count() == 1, f"Origin={origin} → {status}"
    proxied = new_visitor("https://law.example.com")  # 프록시가 Host를 바꾼 경우
    proxied.cookies.set(COOKIE, token)
    assert proxied.post("/logout", headers={"X-Forwarded-Host": "law.example.com"}).status_code != 403
    assert session_count() == 0


def test_session_cookie_is_not_readable_by_scripts():
    fresh_db()
    _, secret = make_user("alice")
    v = new_visitor()
    page = v.post("/login", data={"username": "alice", "otp": pyotp.TOTP(secret).now()}, follow_redirects=False)
    cookie = page.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "secure" not in cookie, cookie


def test_pages_send_security_headers():
    fresh_db()
    page = new_visitor().get("/login")
    csp = page.headers["content-security-policy"]
    for rule in ("default-src 'self'", "frame-ancestors 'none'", "form-action 'self'"):
        assert rule in csp, csp
    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.headers["referrer-policy"] == "same-origin"  # no-referrer면 브라우저가 Origin: null을 보낸다
    assert page.headers["cache-control"] == "no-store"
    assert "https://" not in page.text and "<script>" not in page.text and " style=" not in page.text
    static = new_visitor().get("/static/app.css")  # 업데이트 뒤 옛 CSS·JS를 쓰지 않게 매번 확인
    assert static.headers.get("cache-control") == "no-cache", static.headers.get("cache-control")


def test_large_bodies_are_refused():
    fresh_db()
    assert new_visitor().post("/login", data={"username": "a" * 2_000_000}).status_code == 413


# ── S7: MCP 서브프로세스 ──────────────────────────────────────────────────────

def test_mcp_subprocess_gets_no_secrets_and_a_pinned_package():
    os.environ.update(ENCRYPTION_KEY="enc-secret", CLAUDE_API_KEY="claude-secret", MCP_URL="")
    importlib.reload(tool_executor)  # env·커맨드는 import 시점에 정해진다
    seen = {}

    def fake_popen(cmd, **kwargs):
        seen.update(cmd=cmd, env=kwargs["env"])
        raise FileNotFoundError

    real, tool_executor.subprocess.Popen = tool_executor.subprocess.Popen, fake_popen
    try:
        tool_executor.execute_tool("search_decisions", {"domain": "precedent"})
    finally:
        tool_executor.subprocess.Popen = real
    leaked = {"enc-secret", "claude-secret"} & set(seen["env"].values())
    assert not leaked, f"비밀값이 전달됨: {leaked}"
    assert "PATH" in seen["env"] and seen["env"]["LAW_OC"] == "test-oc"
    package = seen["cmd"][-1]
    assert package.startswith("korean-law-mcp@"), f"버전이 고정되지 않음: {package}"


# ── S8: /policy API ───────────────────────────────────────────────────────────

def test_policy_api_requires_key_and_bounds_input():
    from fastapi.testclient import TestClient
    from api.main import app
    client = TestClient(app)
    url, body = "/api/policy/search", {"query": "개인정보"}
    ok = {"X-API-Key": "k" * 32}

    os.environ.pop("POLICY_API_KEY", None)
    assert client.post(url, json=body).status_code == 503, "키 미설정인데 열려 있음"
    os.environ["POLICY_API_KEY"] = ok["X-API-Key"]
    assert client.post(url, json=body).status_code == 401
    assert client.post(url, json=body, headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.post(url, json=body, headers=ok).status_code == 200
    for bad in ({"query": "q", "n_results": -1}, {"query": "q", "n_results": 10**6}, {"query": "q" * 10000}):
        status = client.post(url, json=bad, headers=ok).status_code
        assert status == 422, f"{str(bad)[:40]} → {status}"
    for path in ("/api/docs", "/redoc", "/openapi.json"):
        assert client.get(path, headers=ok).status_code == 404, f"{path} 노출"


def test_policy_api_port_is_local_by_default():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert '"${POLICY_API_BIND:-127.0.0.1}:8090:8090"' in compose, "8090이 모든 인터페이스에 열림"


if __name__ == "__main__":
    run_tests(globals())
