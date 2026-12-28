# ── 빌드 스테이지 ─────────────────────────────────────────────────────────────
FROM python:3.13-slim AS builder

WORKDIR /app

# 시스템 의존성 (휠이 없는 패키지 빌드용)
RUN apt-get update && apt-get install -y --no-install-recommends \
        gcc \
        g++ \
        libffi-dev \
        libxml2-dev \
        libxslt1-dev \
        zlib1g-dev \
        pkg-config \
    && rm -rf /var/lib/apt/lists/*

# 의존성 먼저 설치 (레이어 캐시 활용)
# 고정 버전(requirements.lock). torch는 CUDA 없는 CPU 빌드를 먼저 설치한다.
COPY requirements.lock .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir --no-deps --index-url https://download.pytorch.org/whl/cpu \
        "$(grep -E '^torch==' requirements.lock)" \
    && pip install --no-cache-dir -r requirements.lock


# ── 런타임 스테이지 ────────────────────────────────────────────────────────────
FROM python:3.13-slim

WORKDIR /app

# sentence-transformers 모델 캐시 경로를 컨테이너 내부로 고정
ENV TRANSFORMERS_CACHE=/app/.cache/huggingface
ENV HF_HOME=/app/.cache/huggingface

# 런타임 시스템 의존성 (폰트, lxml 등)
# curl: compose healthcheck를 curl로 하는 배포(OMV)용
# fonts-nanum: NanumGothic 한글 폰트 → /usr/share/fonts/truetype/nanum/
# fonts-noto-cjk: Noto CJK (fallback)
RUN apt-get update && apt-get install -y --no-install-recommends \
        libxml2 \
        libxslt1.1 \
        fonts-nanum \
        fonts-noto-cjk \
        fontconfig \
        curl \
    && rm -rf /var/lib/apt/lists/* \
    && fc-cache -fv

# 빌드 스테이지에서 설치된 패키지 복사
COPY --from=builder /usr/local/lib/python3.13/site-packages /usr/local/lib/python3.13/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# 앱 소스 복사
COPY web/       ./web/
COPY core/      ./core/
COPY api/       ./api/
COPY prompts/   ./prompts/
COPY data/laws_registry.json ./data/laws_registry.json
COPY start.sh   ./start.sh

# 데이터 디렉토리 생성 (볼륨 마운트 전 owner 설정)
RUN mkdir -p /app/db /app/data/chroma_db /app/.cache/huggingface

# 포트
EXPOSE 8501
EXPOSE 8090

ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# Chroma는 컨테이너 내부 서버 하나만 파일을 연다 (docker exec 스크립트도 같은 서버 사용)
ENV CHROMA_HOST=127.0.0.1
ENV CHROMA_PORT=8000

# 판례·고시 검색: 공개 korean-law-mcp 서버(https://pubax.org/law/). 검색어와 법령 API 키가 그 서버를 거친다.
# 직접 운영하려면 .env의 MCP_URL로 바꾼다.
ENV MCP_URL=https://mcp.gomdori.app/law

# 실행: start.sh가 볼륨 소유자 권한으로 내려간 뒤 chroma(:8000 내부 전용)와 python -m web(:8501 화면 · :8090 API)
RUN chmod +x /app/start.sh
CMD ["/bin/sh", "/app/start.sh"]
