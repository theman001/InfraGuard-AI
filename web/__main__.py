"""
web/__main__.py — 화면(8501)과 /policy API(8090)를 한 프로세스에서 띄운다.

한 프로세스라서 임베딩 모델을 한 번만 올리고, 수집 상태와 잠금을 함께 쓴다.
실행: python -m web
"""

import asyncio
import logging
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")  # core.db 임포트 전에 (DB_PATH 등)

import uvicorn  # noqa: E402

from api.main import app as api_app  # noqa: E402
from web.main import app as web_app  # noqa: E402


def server(app, port: str) -> uvicorn.Server:
    # 접속 기록은 끈다: 검색어가 주소에 남고, 30초마다 오는 상태 확인이 설정 토큰 로그를 밀어낸다
    return uvicorn.Server(uvicorn.Config(app, host=os.environ.get("HOST", "0.0.0.0"), port=int(port),
                                         access_log=False))


async def main() -> None:
    await asyncio.gather(server(web_app, os.environ.get("WEB_PORT", "8501")).serve(),
                         server(api_app, os.environ.get("API_PORT", "8090")).serve())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(main())
