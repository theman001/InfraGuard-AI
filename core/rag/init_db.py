"""
core/rag/init_db.py — 법령 전체 초기 수집 CLI

사용법:
    python -m core.rag.init_db              # 전체 수집 (시행일자 변경된 법령만)
    python -m core.rag.init_db --mst 270351 # 특정 MST만 재수집
    python -m core.rag.init_db --force      # 전체 강제 재수집

수집 흐름:
    law_registry (DB) → API 조회 → 청킹 → sync_law_chunks (증분 동기화) → DB 시행일자 갱신
"""

import argparse
import logging
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent.parent / ".env")  # core.db import 전에 (DB_PATH 등)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger(__name__)


def run(mst_id: str | None = None, force: bool = False) -> None:
    from core.db import init_db
    from core.models import get_all_laws
    from core.rag.chroma_store import get_collection_count
    from core.rag.sync import sync_all

    # DB 초기화 (테이블 + 시드 데이터)
    init_db()

    if mst_id and not any(law.mst_id == mst_id for law in get_all_laws(active_only=True)):
        logger.error(f"MST={mst_id} 를 law_registry에서 찾을 수 없습니다.")
        sys.exit(1)

    result = sync_all(mst_id=mst_id, force=force, log=logger.info)

    logger.info(f"\n{'='*50}")
    logger.info(f"수집 완료 — 갱신 {len(result['updated'])} / 스킵 {len(result['skipped'])} / "
                f"실패 {len(result['failed'])}")
    logger.info(f"ChromaDB 전체 조문 수: {get_collection_count()}")
    for f in result["failed"]:
        logger.warning(f"  - {f['law_name']} (MST={f['mst_id']}): {f['error']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="법령 초기 수집 CLI")
    parser.add_argument("--mst",   type=str, default=None, help="특정 MST ID만 수집")
    parser.add_argument("--force", action="store_true",   help="시행일자 무관 전체 재수집")
    args = parser.parse_args()

    run(mst_id=args.mst, force=args.force)
