"""
web/main.py — 웹 화면 앱

실행: python -m web  (화면 8501 + /policy API 8090)
"""

import logging
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

from core.db import init_db
from core.models import purge_expired_sessions
from core.rag.scheduler import start_scheduler
from web import account, admin, advisory
from web.common import HERE, redirect, render

logger = logging.getLogger(__name__)

_MAX_BODY = 1_000_000
_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
                               "base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    purge_expired_sessions()
    start_scheduler()  # 월간 법령 수집
    yield


app = FastAPI(title="InfraGuard", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


def _same_origin(request: Request) -> bool:
    """CSRF 방어: 상태를 바꾸는 요청은 이 화면에서 보낸 것만 받는다 (포트까지 비교)."""
    source = request.headers.get("origin") or request.headers.get("referer", "")
    hosts = {request.headers.get("host"), request.headers.get("x-forwarded-host")}
    netloc = urlsplit(source).netloc
    return bool(netloc) and netloc in hosts


@app.middleware("http")
async def guard(request: Request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        length = request.headers.get("content-length", "")
        if not length.isdigit() or int(length) > _MAX_BODY:
            return PlainTextResponse("요청이 너무 큽니다.", status_code=413)
        if not _same_origin(request):
            return PlainTextResponse(
                "요청 출처를 확인할 수 없습니다. 리버스 프록시를 쓰면 Host 헤더를 그대로 전달하세요.",
                status_code=403)
    response = await call_next(request)
    response.headers.update(_HEADERS)
    # 화면은 저장하지 않고, 정적 파일은 쓸 때마다 바뀌었는지 확인한다 (업데이트 뒤 옛 CSS·JS 방지)
    response.headers["Cache-Control"] = "no-cache" if request.url.path.startswith("/static/") else "no-store"
    return response


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    if exc.status_code == 303:
        return redirect(exc.headers["Location"])
    text = {403: "접근 권한이 없습니다.", 404: "찾을 수 없습니다."}.get(exc.status_code, "요청을 처리할 수 없습니다.")
    return render(request, "error.html", exc.status_code, text=text)


@app.exception_handler(Exception)
async def server_error(request: Request, exc: Exception):
    logger.error("처리 실패: %s", request.url.path, exc_info=exc)
    return render(request, "error.html", 500, text="처리하지 못했습니다. 서버 로그를 확인하세요.")


@app.get("/_stcore/health")  # 이전 화면이 쓰던 경로를 그대로 둔다 (기존 compose healthcheck)
def health():
    return PlainTextResponse("ok")


@app.get("/")
def home():
    return redirect("/advice")


app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
app.include_router(account.router)
app.include_router(advisory.router)
app.include_router(admin.router)
