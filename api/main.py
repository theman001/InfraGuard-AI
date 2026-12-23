"""
api/main.py — /policy REST API (FastAPI)

n8n → POST /api/policy/search → ChromaDB 검색 결과 반환
LLM 호출 없음. 모든 요청에 X-API-Key 헤더(POLICY_API_KEY) 필요, 키 미설정이면 전부 거부.
"""

import os
import secrets
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from core.rag.chroma_store import search

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Docker에서는 늘 떠 있는 이 프로세스가 월간 수집을 맡는다 (웹 접속을 기다리지 않게)."""
    if os.environ.get("SCHEDULER_IN_API") == "1":
        from core.db import init_schema
        from core.rag.scheduler import start_scheduler
        init_schema()
        start_scheduler()
    yield


# 문서 화면과 스키마는 열지 않는다
app = FastAPI(title="InfraGuard Policy API", docs_url=None, redoc_url=None, openapi_url=None,
              lifespan=lifespan)


@app.middleware("http")
async def require_api_key(request: Request, call_next):
    """본문을 읽기 전에 X-API-Key를 확인한다."""
    expected = os.environ.get("POLICY_API_KEY", "")
    if not expected:
        return JSONResponse(status_code=503, content={"error": "POLICY_API_KEY가 설정되지 않았습니다."})
    # Starlette는 헤더를 latin-1로 디코딩하므로 같은 방식으로 원래 바이트를 되돌린다
    given = request.headers.get("x-api-key", "").encode("latin-1")
    if not secrets.compare_digest(given, expected.encode()):
        return JSONResponse(status_code=401, content={"error": "인증에 실패했습니다."})
    return await call_next(request)


class PolicySearchRequest(BaseModel):
    query: str = Field("", max_length=1000)
    n_results: int = Field(5, ge=1, le=20)
    sector: Optional[str] = Field(None, max_length=100)
    cert: Optional[str] = Field(None, max_length=100)
    law_type: Optional[str] = Field(None, max_length=100)


@app.post("/api/policy/search")
def policy_search(req: PolicySearchRequest):  # def: 블로킹 검색을 스레드풀에서 실행
    """법령 조문 검색. chroma_store.search()를 직접 래핑."""
    if not req.query or not req.query.strip():
        return JSONResponse(
            status_code=400,
            content={"error": "query는 필수 항목입니다."},
        )

    try:
        results = search(
            query=req.query,
            n_results=req.n_results,
            sector=req.sector,
            cert=req.cert,
            law_type=req.law_type,
        )
    except Exception:
        return JSONResponse(
            status_code=500,
            content={"error": "검색 중 오류가 발생했습니다."},
        )

    return {
        "query": req.query,
        "result_count": len(results),
        "results": results,
    }
