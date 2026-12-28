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
    ROOT, TMP, fresh_db, run_tests,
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


_SERVICES = {"python": 'case "$1" in -m) /bin/sleep 2;; esac; exit 0', "chroma": "exit 1",
             "sleep": "/bin/sleep 0.2"}


def test_dead_services_are_restarted():
    calls = run_start_script({**_SERVICES, "id": "echo 1000"})
    started = [c for c in calls if c.startswith("chroma ")]
    assert len(started) >= 2, f"chroma가 죽은 뒤 다시 뜨지 않음 ({len(started)}회)"
    assert "python -m web" in calls, calls


def test_container_drops_root_to_the_volume_owner():
    for owner, expected in (("1234", "1234"), ("0", "10001")):
        calls = run_start_script({**_SERVICES, "id": "echo 0", "stat": f"echo {owner}",
                                  "chown": "exit 0", "setpriv": "exit 0"})
        assert any(c.startswith(f"setpriv --reuid={expected} --regid={expected} --clear-groups") for c in calls), \
            f"root로 계속 실행: {calls[:4]}"
        assert any(c.startswith(f"chown -R {expected}:{expected}") and "/app/db" in c for c in calls), calls[:4]
        assert not any(c.startswith(("python -m web", "chroma")) for c in calls), "root인 채로 서비스를 띄움"


def stub_package(body: str = "class SentenceTransformer: pass\n") -> str:
    """새 프로세스가 진짜 모델 대신 읽을 sentence_transformers 대역. 반환값: PYTHONPATH에 넣을 폴더."""
    folder = Path(TMP) / f"stub{time.time_ns()}"
    (folder / "sentence_transformers").mkdir(parents=True)
    (folder / "sentence_transformers" / "__init__.py").write_text(body, encoding="utf-8")
    return str(folder)


def test_one_process_serves_the_screen_and_the_policy_api():
    web, api = free_port(), free_port()
    env = {**os.environ, "PYTHONPATH": stub_package(), "HOST": "127.0.0.1", "WEB_PORT": str(web),
           "API_PORT": str(api), "POLICY_API_KEY": "k", "DB_PATH": str(Path(TMP) / "serve.db")}
    proc = subprocess.Popen([sys.executable, "-B", "-m", "web"], cwd=ROOT, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for _ in range(150):
            try:
                if requests.get(f"http://127.0.0.1:{web}/_stcore/health", timeout=1).text == "ok":
                    break
            except requests.ConnectionError:
                time.sleep(0.2)
        assert requests.get(f"http://127.0.0.1:{web}/login", timeout=5).status_code == 200
        status = requests.post(f"http://127.0.0.1:{api}/api/policy/search", json={"query": "q"}, timeout=5).status_code
        assert status == 401, f"API 포트 → {status}"
        assert requests.get(f"http://127.0.0.1:{api}/login", timeout=5).status_code == 401, "API 포트에 화면이 열림"
        proc.send_signal(signal.SIGTERM)  # docker stop
        proc.wait(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
        out = proc.communicate()[0]
    assert proc.returncode in (0, -signal.SIGTERM), f"{proc.returncode}: {out[-300:]}"


def test_model_is_loaded_once_when_requests_arrive_together():
    stub = stub_package("import time\nloads = []\n"
                        "class SentenceTransformer:\n"
                        "    def __init__(self, name):\n        time.sleep(0.2)\n        loads.append(name)\n")
    code = ("import threading, sentence_transformers\nfrom core.rag import embedder\n"
            "t = [threading.Thread(target=embedder.get_model) for _ in range(4)]\n"
            "[x.start() for x in t]\n[x.join() for x in t]\nprint(len(sentence_transformers.loads))")
    out = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, env={**os.environ, "PYTHONPATH": stub},
                         capture_output=True, text=True, timeout=60)
    assert out.stdout.strip().splitlines()[-1] == "1", out.stdout + out.stderr[-300:]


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


def test_scheduler_runs_in_the_web_process_and_shares_the_collection_lock():
    from fastapi.testclient import TestClient
    from core.rag import scheduler, sync
    from web.main import app

    fresh_db()
    calls, gate = [], threading.Event()

    def slow(**kwargs):
        calls.append(kwargs)
        gate.wait(timeout=10)
        return {"updated": [], "skipped": [], "failed": []}

    real, sync.sync_all = sync.sync_all, slow
    try:
        with TestClient(app):  # 컨테이너 기동 = lifespan. 화면 접속을 기다리지 않는다
            assert scheduler._scheduler and scheduler._scheduler.running, "기동 시 스케줄러가 안 뜸"
            job = scheduler._scheduler.get_job("monthly_law_sync")
            assert sync.start_job("수동 수집")
            job.func(*job.args, **job.kwargs)  # 수동 수집 중에 예약 시각이 온 상황
            time.sleep(0.3)
            assert len(calls) == 1, "수동 수집과 예약 수집이 겹쳐 돎"
    finally:
        gate.set()
        for _ in range(50):
            if not sync.job_status()["running"]:
                break
            time.sleep(0.1)
        sync.sync_all = real
        if scheduler._scheduler:
            scheduler._scheduler.shutdown(wait=False)
            scheduler._scheduler = None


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
    unused = ("langchain", "xhtml2pdf", "streamlit")
    assert not [u for u in unused if u in read("requirements.txt")], "안 쓰는 의존성이 남음"
    lines = [l.strip() for l in read("requirements.lock").splitlines()]
    pins = [l for l in lines if l and not l.startswith(("#", "-"))]
    assert pins and all("==" in l for l in pins), "버전이 고정되지 않은 항목"
    assert any(re.match(r"torch==[\d.]+\+cpu", l) for l in pins), "CPU torch가 아님"
    assert not [l for l in pins if l.startswith(("nvidia", "langchain", "xhtml2pdf", "pycairo"))]
    assert not [l for l in pins if l.startswith(("streamlit", "extra-streamlit"))], "lock에 streamlit이 남음"
    wanted = {re.split(r"[<>=\[]", l)[0].strip().lower() for l in read("requirements.txt").splitlines()
              if l.strip() and not l.startswith("#")}
    have = {l.split("==")[0].split("[")[0].lower() for l in pins}
    assert wanted <= have, f"lock에 빠진 패키지: {wanted - have}"
    docker = read("Dockerfile")
    assert "requirements.lock" in docker and "download.pytorch.org/whl/cpu" in docker
    assert re.search(r"^\s+curl \\$", docker, re.M), "compose에서 curl로 healthcheck하는 배포가 있다"


def test_law_search_uses_the_public_server_unless_overridden():
    # 이미지 기본값이어야 compose를 따로 관리하는 배포(OMV)에도 적용되고, .env로 바꿀 수 있다
    assert re.search(r"^ENV MCP_URL=https://mcp\.gomdori\.app/law$", read("Dockerfile"), re.M)
    services = compose()["services"]
    assert not [e for e in services["infra-guard"]["environment"] if e.startswith("MCP_URL")], \
        "compose 값이 .env보다 우선해 덮어쓴다"
    assert "korean-law-mcp" not in services["infra-guard"].get("depends_on", [])
    assert services["korean-law-mcp"]["profiles"] == ["local-mcp"], "로컬 MCP 서버가 선택 구성이 아님"


def test_web_port_can_be_bound_and_put_behind_tls():
    services = compose()["services"]
    assert services["infra-guard"]["ports"][0] == "${WEB_BIND:-0.0.0.0}:8501:8501"
    assert services["caddy"]["profiles"] == ["tls"], "TLS 프록시가 선택 구성이 아님"
    assert "infra-guard:8501" in json.dumps(services["caddy"]["command"])


def test_repository_has_ci_and_no_personal_paths():
    assert "Users\\" not in read("run.bat") and "%~dp0" in read("run.bat")
    assert "-m web" in read("run.bat")
    workflow = read(".github/workflows/test.yml")
    for path in ROOT.glob("test/test_*.py"):
        if path.name not in ("test_integration.py", "test_phase3.py", "test_laws.py"):  # 실제 API가 필요
            assert path.name in workflow, f"CI에서 빠진 검사: {path.name}"


if __name__ == "__main__":
    run_tests(globals())
