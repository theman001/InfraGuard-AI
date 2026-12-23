"""
test/test_critical.py — 치명 결함 회귀 검사 (REVIEW.md S1·S2·A1~A4)

외부 네트워크, API 키, 임베딩 모델 없이 실행된다. DB와 Chroma는 임시 폴더를 쓴다.
실행: python -B test/test_critical.py
"""

import fnmatch
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(os.environ.get("TEST_TMP") or tempfile.mkdtemp(prefix="infraguard-test-"))
os.environ.update(TEST_TMP=str(TMP), DB_PATH=str(TMP / "app.db"), CHROMA_PATH=str(TMP / "chroma"),
                  CLAUDE_DEBUG="0", LAW_OC_ID="test-oc",
                  ENCRYPTION_KEY="dGVzdC1vbmx5LWZlcm5ldC1rZXktMzItYnl0ZXMhISE=")


def _vec(text: str) -> list[float]:
    rnd = random.Random(text)
    return [rnd.random() for _ in range(32)]


_embedder = types.ModuleType("core.rag.embedder")
_embedder.embed_texts = lambda texts, batch_size=32: [_vec(t) for t in texts]
_embedder.embed_query = _vec
sys.modules["core.rag.embedder"] = _embedder

# Node가 없는 컨테이너와 같은 조건에서 import
_path = os.environ["PATH"]
os.environ["PATH"] = str(TMP)
import core.advisor.tool_executor as tool_executor  # noqa: E402
os.environ["PATH"] = _path

import pyotp  # noqa: E402


# ── 앱 헬퍼 ───────────────────────────────────────────────────────────────────

def fresh_db() -> None:
    from core.db import DB_PATH, init_db
    DB_PATH.unlink(missing_ok=True)
    init_db()


def new_visitor():
    from streamlit.testing.v1 import AppTest
    import app.components.auth as authmod
    authmod._read_cookie = lambda name: None  # 쿠키 없이 접속한 방문자
    at = AppTest.from_file(str(ROOT / "app" / "main.py"), default_timeout=60)
    at.run()
    return at


def admin_first_login(at, token: str | None = None) -> None:
    at.text_input(key="login_username").input("admin").run()
    if token is not None and any(t.key == "login_setup_token" for t in at.text_input):
        at.text_input(key="login_setup_token").input(token)
    at.button(key="btn_admin_first").click().run()


def otp_login(at, username: str, secret: str) -> None:
    at.text_input(key="login_username").input(username).run()
    at.text_input(key="login_otp").input(pyotp.TOTP(secret).now())
    at.button(key="btn_login").click().run()


# ── S1: admin 최초 로그인 ─────────────────────────────────────────────────────

def test_admin_first_login_requires_setup_token():
    fresh_db()
    at = new_visitor()
    admin_first_login(at)
    assert at.session_state["user"] is None, "설정 토큰 없이 admin 로그인이 됨"
    at = new_visitor()
    admin_first_login(at, "wrong-token")
    assert at.session_state["user"] is None, "틀린 토큰으로 로그인이 됨"
    from core.auth import admin_setup_token
    at = new_visitor()
    admin_first_login(at, admin_setup_token())
    assert at.session_state["user"]["username"] == "admin"


def test_admin_without_otp_can_only_register_otp():
    fresh_db()
    from core import auth, models
    other = models.create_user("other", pyotp.random_base32())
    at = new_visitor()
    admin_first_login(at, getattr(auth, "admin_setup_token", lambda: "")())
    keys = {b.key for b in at.button if b.key}
    assert "btn_otp_register" in keys
    assert not keys & {f"role_{other['id']}", "btn_rag_reset"}, "OTP 등록 전에 관리 기능이 노출됨"

    at.button(key="btn_otp_register").click().run()
    at.text_input(key="admin_otp_input").input(pyotp.TOTP(at.session_state["admin_otp_secret"]).now())
    at.button(key="btn_admin_otp_done").click().run()
    assert f"role_{other['id']}" in {b.key for b in at.button if b.key}, "OTP 등록 후에도 관리 기능이 안 보임"


def test_sessions_of_admin_without_otp_are_revoked_on_start():
    fresh_db()
    from core import auth, models
    auth.ensure_admin_exists()
    admin_id = models.get_user_by_username("admin")["id"]
    models.create_session_token(admin_id, "old-token", "2099-01-01 00:00:00")
    auth._started = False  # 재기동
    auth.ensure_admin_exists()
    assert models.get_session_user("old-token") is None, "토큰 없이 발급됐던 admin 세션이 남아 있음"


# ── S2: 가입 승인 ─────────────────────────────────────────────────────────────

def test_signup_waits_for_admin_approval():
    fresh_db()
    from core import models
    at = new_visitor()
    at.text_input(key="reg_username").input("newbie")
    at.button(key="btn_reg_next").click().run()
    secret = at.session_state["register_secret"]
    at.text_input(key="reg_otp").input(pyotp.TOTP(secret).now())
    at.button(key="btn_reg_done").click().run()
    user = models.get_user_by_username("newbie")
    assert user["status"] == "pending", f"가입 즉시 {user['status']}"

    at = new_visitor()
    otp_login(at, "newbie", secret)
    assert at.session_state["user"] is None, "승인 전에 로그인됨"

    admin_secret = pyotp.random_base32()
    models.update_user_totp("admin", admin_secret, 1)
    at = new_visitor()
    otp_login(at, "admin", admin_secret)
    at.session_state["page"] = "admin"
    at.run()
    at.button(key=f"activate_{user['id']}").click().run()

    at = new_visitor()
    otp_login(at, "newbie", secret)
    assert at.session_state["user"]["username"] == "newbie"


# ── A1: Docker 빌드 컨텍스트 ──────────────────────────────────────────────────

def test_docker_context_includes_every_copy_source():
    rules = [line.strip() for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
             if line.strip() and not line.startswith("#")]

    def excluded(path: str) -> bool:
        # ponytail: fnmatch 근사 (마지막 일치 규칙 우선). 중첩 와일드카드 규칙이 생기면 docker-py로.
        result = False
        for rule in rules:
            if fnmatch.fnmatch(path, rule.lstrip("!").rstrip("/")):
                result = not rule.startswith("!")
        return result

    sources = re.findall(r"^COPY\s+(?!--from)(\S+)", (ROOT / "Dockerfile").read_text(encoding="utf-8"), re.M)
    missing = [s for s in sources if excluded(s.rstrip("/"))]
    assert not missing, f".dockerignore가 COPY 대상을 제외함: {missing}"


# ── A2: 시행 중인 법령 수집 ───────────────────────────────────────────────────

def test_collector_returns_the_version_in_force():
    from core.rag import collector

    def xml(date: str) -> bytes:
        return (f"<법령><기본정보><법령ID>011357</법령ID><시행일자>{date}</시행일자></기본정보>"
                "<조문><조문단위 조문키='0001001'><조문번호>1</조문번호><조문여부>조문</조문여부>"
                "<조문내용>제1조</조문내용></조문단위></조문></법령>").encode()

    def fake_get(url, timeout):
        if "target=eflaw" in url and "ID=011357" in url:
            body = xml("20260911")
        elif "MST=270351" in url:
            body = xml("20251002")
        else:
            raise AssertionError(f"예상 밖 URL: {url}")
        return types.SimpleNamespace(content=body, raise_for_status=lambda: None)

    real_get, collector.requests.get = collector.requests.get, fake_get
    collector.REQUEST_INTERVAL = 0
    try:
        _, effective = collector.fetch_law_xml("270351")
    finally:
        collector.requests.get = real_get
    assert effective == "20260911", f"옛 공포본(시행 {effective})을 가져옴"


# ── A4: 판례 검색 ─────────────────────────────────────────────────────────────

def test_precedent_search_calls_mcp_over_http():
    seen = []

    class FakeMcp(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.headers, body))
            failed = body["params"]["arguments"].get("domain") == "boom"
            out = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": {
                "content": [{"type": "text", "text": "판례 결과"}], "isError": failed}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), FakeMcp)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    tool_executor._MCP_URL = f"http://127.0.0.1:{server.server_port}/mcp"
    try:
        out = tool_executor.execute_tool("search_decisions", {"domain": "precedent", "query": "q"},
                                         law_api_key="user-oc")
        assert out == "판례 결과", out.splitlines()[0]
        headers, body = seen[0]
        assert headers.get("x-law-oc") == "user-oc", "사용자 법령 키가 전달되지 않음"
        assert body["method"] == "tools/call" and body["params"]["name"] == "search_decisions"
        assert tool_executor.execute_tool("search_decisions", {"domain": "boom"}).startswith("[ERROR]")
    finally:
        server.shutdown()


def test_failed_tool_call_is_marked_as_error():
    from core.advisor import claude_client as cc
    ns = types.SimpleNamespace
    final = json.dumps({key: [] for key in cc._REQUIRED_KEYS})
    replies = iter([
        ns(stop_reason="tool_use", usage=None,
           content=[ns(type="tool_use", name="search_decisions", input={}, id="t1")]),
        ns(stop_reason="end_turn", usage=None, content=[ns(type="text", text=final)]),
    ])
    sent = []

    class FakeClient:
        def __init__(self, **kwargs):
            self.messages = self.beta = self

        def create(self, **kwargs):
            sent.append(list(kwargs["messages"]))
            return next(replies)

    real = cc.anthropic.Anthropic, cc.execute_tool
    cc.anthropic.Anthropic, cc.execute_tool = FakeClient, lambda *a, **k: "[ERROR] down"
    try:
        cc.generate_advisory(None, "", "q", [], claude_api_key="k")
    finally:
        cc.anthropic.Anthropic, cc.execute_tool = real
    assert sent[1][-1]["content"][0].get("is_error") is True, "도구 실패가 정상 결과로 전달됨"


def test_stdio_tool_failure_is_also_marked():
    out = tool_executor._extract_mcp_content({"content": [{"type": "text", "text": "실패"}], "isError": True})
    assert out.startswith("[ERROR]"), "stdio 경로의 도구 실패가 정상 결과로 처리됨"


# ── A3: 두 프로세스의 벡터 DB 공유 ────────────────────────────────────────────

def _chunk(name: str):
    from core.rag.chunker import LawChunk
    return LawChunk(name, name, "m", "", "1", "", "제1조", "본문 " + name, "", "공통", "", "")


def test_vector_store_survives_resync_from_another_process():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    chroma = Path(sys.executable).parent / "chroma"
    server = subprocess.Popen(
        [str(chroma if chroma.exists() else shutil.which("chroma")), "run", "--path", str(TMP / "chroma"),
         "--host", "127.0.0.1", "--port", str(port)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.environ.update(CHROMA_HOST="127.0.0.1", CHROMA_PORT=str(port))
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.2)
        from core.rag import chroma_store as cs
        names = lambda: [r["law_name"] for r in cs.search("q", n_results=10)]
        cs.upsert_chunks([_chunk("before")])              # API 프로세스가 컬렉션을 연 상태
        assert names() == ["before"]
        subprocess.run([sys.executable, "-B", __file__, "--writer"], check=True)  # 관리자 초기화+재수집
        assert names() == ["after"]
    finally:
        server.terminate()
        server.wait(timeout=10)


def run_tests(namespace: dict) -> None:
    failed = 0
    for name, test in list(namespace.items()):
        if not name.startswith("test_") or not callable(test):
            continue
        try:
            test()
            print(f"PASS {name}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name} — {type(e).__name__}: {str(e)[:160]}")
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    if "--writer" in sys.argv:
        from core.rag import chroma_store as cs
        cs._get_client().delete_collection(cs.COLLECTION_NAME)  # 컬렉션 ID가 바뀌는 상황
        cs.upsert_chunks([_chunk("after")])
        sys.exit(0)

    run_tests(globals())
