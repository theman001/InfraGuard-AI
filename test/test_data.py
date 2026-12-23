"""
test/test_data.py — 데이터·비밀값 결함 회귀 검사 (REVIEW.md S9~S11, S13, S14, B6)

test_critical.py의 환경(임시 DB·Chroma, 임베딩 대역)을 그대로 쓴다.
실행: python -B test/test_data.py
"""

import hmac
import os
import struct
import subprocess
import sys
import time
import types

from test_critical import (  # noqa: I001 — 먼저 import해야 환경이 설정된다
    ROOT, TMP, fresh_db, new_visitor, run_tests,
)
from test_security import make_user, try_login

import pyotp


def raw(sql: str, *params) -> list:
    from core.db import get_conn
    with get_conn() as conn:
        return [tuple(r) for r in conn.execute(sql, params).fetchall()]


def python(code: str, **env) -> subprocess.CompletedProcess:
    """새 프로세스에서 실행. env 값이 None이면 그 변수를 없앤다."""
    full = {**os.environ, **env}
    full = {k: v for k, v in full.items() if v is not None}
    return subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, env=full,
                          capture_output=True, text=True, timeout=120)


# ── S9·S10: 법령 API ──────────────────────────────────────────────────────────

def _record_law_requests(run) -> list[str]:
    from core.rag import collector
    urls = []

    def fake_get(url, timeout):
        urls.append(url)
        return types.SimpleNamespace(content=b"<x/>", raise_for_status=lambda: None)

    real, collector.requests.get = collector.requests.get, fake_get
    collector.REQUEST_INTERVAL = 0
    try:
        run(collector)
    except ValueError as e:
        urls.append(f"ValueError: {e}")
    finally:
        collector.requests.get = real
    return urls


def test_law_requests_use_https():
    urls = _record_law_requests(lambda c: c.fetch_law_xml("270351"))
    assert urls[0].startswith("https://"), urls[0]


def test_law_collection_needs_a_configured_key():
    saved = os.environ.pop("LAW_OC_ID")
    try:
        urls = _record_law_requests(lambda c: c.fetch_law_xml("270351"))
    finally:
        os.environ["LAW_OC_ID"] = saved
    assert len(urls) == 1 and "LAW_OC_ID" in urls[0], f"키 없이 요청을 보냄: {urls[0][:80]}"


def test_no_personal_law_key_left_in_the_code():
    hits = [str(p.relative_to(ROOT)) for folder in ("core", "app", "api", "test")
            for p in (ROOT / folder).rglob("*.py")
            if "the" + "man" in p.read_text(encoding="utf-8")]
    assert not hits, f"하드코딩된 개인 키: {hits}"


# ── S11: 저장 데이터 ──────────────────────────────────────────────────────────

def test_totp_secret_is_encrypted_at_rest():
    fresh_db()
    _, secret = make_user("alice")
    stored = raw("SELECT totp_secret FROM users WHERE username = 'alice'")[0][0]
    assert secret not in stored, "OTP 시크릿이 평문으로 저장됨"
    assert try_login("alice", pyotp.TOTP(secret).now()).session_state["user"], "암호화 후 로그인 실패"


def test_existing_plaintext_secrets_are_encrypted_on_startup():
    fresh_db()
    from core.db import get_conn, init_db
    secret = pyotp.random_base32()
    with get_conn() as conn:
        conn.execute("INSERT INTO users (username, totp_secret, totp_enabled) VALUES ('old', ?, 1)", (secret,))
    init_db()
    init_db()  # 두 번 돌아도 이중 암호화하지 않는다
    stored = raw("SELECT totp_secret FROM users WHERE username = 'old'")[0][0]
    assert secret not in stored, "기존 평문 시크릿이 그대로 남음"
    assert try_login("old", pyotp.TOTP(secret).now()).session_state["user"], "마이그레이션 후 로그인 실패"


def _empty_secret_code() -> str:
    """빈 키의 TOTP 코드 (pyotp 2.9는 만들어 주고, 최신판은 거부한다)."""
    digest = hmac.new(b"", struct.pack(">Q", int(time.time()) // 30), "sha1").digest()
    offset = digest[-1] & 15
    return f"{(int.from_bytes(digest[offset:offset + 4], 'big') & 0x7FFFFFFF) % 10**6:06d}"


def test_undecryptable_secret_does_not_open_the_account():
    """ENCRYPTION_KEY가 바뀌면 복호화 결과가 빈 문자열이 된다. 빈 시크릿의 코드는 누구나 계산할 수 있다."""
    fresh_db()
    from cryptography.fernet import Fernet
    from core.db import get_conn
    make_user("alice")
    foreign = Fernet(Fernet.generate_key()).encrypt(b"JBSWY3DPEHPK3PXP").decode()
    with get_conn() as conn:
        conn.execute("UPDATE users SET totp_secret = ? WHERE username = 'alice'", (foreign,))
    at = try_login("alice", _empty_secret_code())
    assert at.session_state["user"] is None, "빈 시크릿 코드로 로그인됨"


def test_session_token_is_stored_as_a_hash():
    fresh_db()
    from core import models
    _, secret = make_user("alice")
    at = try_login("alice", pyotp.TOTP(secret).now())
    token = at.session_state["_session_token"]
    stored = raw("SELECT token FROM sessions")[0][0]
    assert stored != token, "세션 토큰 원문이 DB에 저장됨"
    assert models.get_session_user(token), "원문 토큰으로 조회가 안 됨"
    assert models.get_session_user(stored) is None, "DB에서 읽은 값으로 로그인 가능"


# ── S13·S14: 기본값 ───────────────────────────────────────────────────────────

def test_debug_log_is_off_unless_asked_for():
    out = python("from core.advisor import debug_logger as d; print(d._ENABLED)", CLAUDE_DEBUG=None)
    assert out.stdout.strip() == "False", "디버그 로그가 기본으로 켜져 있음"


def test_startup_fails_without_an_encryption_key():
    out = python("from core.db import init_db; init_db()",
                 ENCRYPTION_KEY=None, DB_PATH=str(TMP / "nokey.db"))
    text = out.stdout + out.stderr
    assert out.returncode != 0, "암호화 키 없이 시작됨"
    assert "ENCRYPTION_KEY" in text and "ENCRYPTION_KEY=" not in text, "생성한 키를 로그에 출력함"


# ── B6: DB ────────────────────────────────────────────────────────────────────

def test_add_law_returns_the_new_entry():
    fresh_db()
    from core import models
    entry = models.add_law("시험법", "999999", "법률", "공통")
    assert entry and entry.mst_id == "999999", f"반환값: {entry}"


def test_deleting_a_user_removes_their_sessions():
    fresh_db()
    from core import models
    user, _ = make_user("alice")
    models.create_session_token(user["id"], "t1", "2099-01-01 00:00:00")
    models.delete_user(user["id"])
    assert raw("SELECT COUNT(*) FROM sessions")[0][0] == 0, "삭제된 사용자의 세션이 남음"


def test_foreign_keys_are_enforced():
    fresh_db()
    assert raw("PRAGMA foreign_keys")[0][0] == 1


if __name__ == "__main__":
    run_tests(globals())
