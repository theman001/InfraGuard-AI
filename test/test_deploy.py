"""
test/test_deploy.py — 운영·배포 결함 회귀 검사 (REVIEW.md A9, O3, O4, S11, S15, 6절)

Docker 없이 실행한다. start.sh는 가짜 명령(PATH)으로 돌려 동작을 확인한다.
실행: python -B test/test_deploy.py
"""

import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from test_critical import (  # noqa: I001 — 먼저 import해야 환경이 설정된다
    ROOT, TMP, fresh_db, new_visitor, run_tests,
)

import requests
import yaml


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ── start.sh ──────────────────────────────────────────────────────────────────

def run_start_script(stubs: dict[str, str]) -> list[str]:
    """stubs의 셸 조각을 명령으로 만들어 start.sh를 실행하고 호출 기록을 반환한다."""
    box = Path(TMP) / f"start{time.time_ns()}"
    box.mkdir()
    log = box / "calls"
    log.touch()
    for name, body in stubs.items():
        path = box / name
        path.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\n{body}\n', encoding="utf-8")
        path.chmod(0o755)
    env = {**os.environ, "PATH": f"{box}:/usr/bin:/bin"}
    proc = subprocess.Popen(["/bin/sh", str(ROOT / "start.sh")], env=env, cwd=ROOT, start_new_session=True,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        proc.wait(timeout=20)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # 백그라운드 감시 루프까지 정리
        except ProcessLookupError:
            pass
    return log.read_text(encoding="utf-8").splitlines()


_SERVICES = {"python": "exit 0", "chroma": "exit 1", "uvicorn": "exit 1", "sleep": "/bin/sleep 0.2",
             "streamlit": "/bin/sleep 2"}


def test_dead_services_are_restarted():
    calls = run_start_script({**_SERVICES, "id": "echo 1000"})
    for name in ("chroma", "uvicorn"):
        started = [c for c in calls if c.startswith(name + " ")]
        assert len(started) >= 2, f"{name}이 죽은 뒤 다시 뜨지 않음 ({len(started)}회)"


def test_container_drops_root_to_the_volume_owner():
    for owner, expected in (("1234", "1234"), ("0", "10001")):
        calls = run_start_script({**_SERVICES, "id": "echo 0", "stat": f"echo {owner}",
                                  "chown": "exit 0", "setpriv": "exit 0"})
        assert any(c.startswith(f"setpriv --reuid={expected} --regid={expected} --clear-groups") for c in calls), \
            f"root로 계속 실행: {calls[:4]}"
        assert any(c.startswith(f"chown -R {expected}:{expected}") and "/app/db" in c for c in calls), calls[:4]
        assert not any(c.startswith(("uvicorn", "streamlit", "chroma")) for c in calls), "root인 채로 서비스를 띄움"


# ── A9: healthcheck·스케줄러 ──────────────────────────────────────────────────

def compose() -> dict:
    return yaml.safe_load(read("docker-compose.yml"))


def test_healthcheck_needs_only_what_the_image_has():
    test = compose()["services"]["infra-guard"]["healthcheck"]["test"]
    assert test[:3] == ["CMD", "python", "-c"], f"이미지에 없는 도구를 씀: {test[:2]}"

    class Ok(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Ok)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    up = subprocess.run([sys.executable, "-c", test[3].replace("8501", str(server.server_port))])
    server.shutdown()
    down = subprocess.run([sys.executable, "-c", test[3].replace("8501", str(free_port()))],
                          capture_output=True)
    assert up.returncode == 0 and down.returncode != 0, (up.returncode, down.returncode)


def test_scheduler_runs_without_a_web_visitor():
    from fastapi.testclient import TestClient
    from api.main import app
    from core.db import DB_PATH, get_conn
    from core.rag import scheduler

    DB_PATH.unlink(missing_ok=True)
    os.environ["SCHEDULER_IN_API"] = "1"
    try:
        with TestClient(app):
            assert scheduler._scheduler and scheduler._scheduler.running, "API 기동 시 스케줄러가 안 뜸"
        with get_conn() as conn:
            assert conn.execute("SELECT COUNT(*) FROM law_registry").fetchone()[0] > 0
            assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0, \
                "API 프로세스가 admin을 만듦 (설정 토큰이 두 개가 된다)"
        scheduler._scheduler.shutdown(wait=False)
        scheduler._scheduler = None
        fresh_db()
        new_visitor()
        assert scheduler._scheduler is None, "웹 프로세스에서도 스케줄러가 떠 두 번 수집함"
    finally:
        os.environ.pop("SCHEDULER_IN_API")
    assert "SCHEDULER_IN_API=1" in read("Dockerfile")


# ── O3: API 동시 처리 ─────────────────────────────────────────────────────────

def test_search_requests_are_not_serialised():
    import uvicorn
    import api.main

    def slow_search(**kwargs):
        time.sleep(1)
        return []

    real, api.main.search = api.main.search, slow_search
    os.environ["POLICY_API_KEY"] = "k"
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(api.main.app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        while not server.started:
            time.sleep(0.05)
        codes = []
        url = f"http://127.0.0.1:{port}/api/policy/search"
        calls = [threading.Thread(target=lambda: codes.append(requests.post(
            url, json={"query": "q"}, headers={"X-API-Key": "k"}, timeout=20).status_code)) for _ in range(3)]
        started = time.time()
        for c in calls:
            c.start()
        for c in calls:
            c.join()
        took = time.time() - started
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        api.main.search = real
    assert codes == [200] * 3 and took < 2.5, f"{codes} {took:.1f}초 (직렬 처리)"


# ── O4·6절: 이미지와 저장소 ───────────────────────────────────────────────────

def test_image_installs_a_pinned_cpu_only_set():
    unused = ("langchain", "xhtml2pdf")
    assert not [u for u in unused if u in read("requirements.txt")], "안 쓰는 의존성이 남음"
    lines = [l.strip() for l in read("requirements.lock").splitlines()]
    pins = [l for l in lines if l and not l.startswith(("#", "-"))]
    assert pins and all("==" in l for l in pins), "버전이 고정되지 않은 항목"
    assert any(re.match(r"torch==[\d.]+\+cpu", l) for l in pins), "CPU torch가 아님"
    assert not [l for l in pins if l.startswith(("nvidia", "langchain", "xhtml2pdf", "pycairo"))]
    wanted = {re.split(r"[<>=\[]", l)[0].strip().lower() for l in read("requirements.txt").splitlines()
              if l.strip() and not l.startswith("#")}
    have = {l.split("==")[0].split("[")[0].lower() for l in pins}
    assert wanted <= have, f"lock에 빠진 패키지: {wanted - have}"
    docker = read("Dockerfile")
    assert "requirements.lock" in docker and "download.pytorch.org/whl/cpu" in docker


def test_web_port_can_be_bound_and_put_behind_tls():
    services = compose()["services"]
    assert services["infra-guard"]["ports"][0] == "${WEB_BIND:-0.0.0.0}:8501:8501"
    assert services["caddy"]["profiles"] == ["tls"], "TLS 프록시가 선택 구성이 아님"
    assert "infra-guard:8501" in json.dumps(services["caddy"]["command"])


def test_repository_has_ci_and_no_personal_paths():
    assert "Users\\" not in read("run.bat") and "%~dp0" in read("run.bat")
    workflow = read(".github/workflows/test.yml")
    for path in ROOT.glob("test/test_*.py"):
        if path.name not in ("test_integration.py", "test_phase3.py", "test_laws.py"):  # 실제 API가 필요
            assert path.name in workflow, f"CI에서 빠진 검사: {path.name}"


if __name__ == "__main__":
    run_tests(globals())
