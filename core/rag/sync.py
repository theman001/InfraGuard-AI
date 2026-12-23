"""
core/rag/sync.py — 법령 수집 (스케줄러·CLI·관리자 화면 공용)

법령 하나씩 새로 받아 교체한다. 수집에 실패한 법령은 기존 조문이 그대로 남는다.
"""

import logging
import threading

from core.db import reset_law_registry
from core.models import get_all_laws, update_effective_date
from core.rag.chunker import parse_chunks
from core.rag.collector import fetch_law_xml, get_law_name_from_xml
# chroma_store는 실행 시점에 임포트 (sentence-transformers 로딩 지연)

logger = logging.getLogger(__name__)


def sync_all(*, mst_id: str | None = None, force: bool = False, rebuild: bool = False,
             oc_id: str = "", log=logger.info) -> dict:
    """
    활성 법령을 수집해 벡터 DB에 반영한다.

    Args:
        mst_id:  지정하면 그 법령만
        force:   시행일이 같아도 다시 받아 비교
        rebuild: 법령 목록을 기본값으로 되돌리고, 내용이 같아도 전부 다시 임베딩 (force 포함)
        oc_id:   법령 API 키. 없으면 LAW_OC_ID
        log:     진행 문구를 받는 함수

    Returns:
        {"updated": [...], "skipped": [...], "failed": [{law_name, mst_id, error}, ...]}
    """
    from core.rag import chroma_store as store

    if rebuild and mst_id is None:
        log(f"법령 목록을 기본값 {reset_law_registry()}건으로 초기화")
    laws = get_all_laws(active_only=True)
    targets = [law for law in laws if mst_id is None or law.mst_id == mst_id]
    result = {"updated": [], "skipped": [], "failed": []}

    for i, entry in enumerate(targets, 1):
        log(f"[{i}/{len(targets)}] {entry.law_name}")
        try:
            soup, effective_date = fetch_law_xml(entry.mst_id, oc_id)
            if (not (force or rebuild) and entry.last_effective_date == effective_date
                    and store.has_law(entry.mst_id)):
                log(f"  → 시행일 동일 ({effective_date}), 스킵")
                result["skipped"].append(entry.law_name)
                continue

            chunks = parse_chunks(
                soup=soup, mst_id=entry.mst_id,
                law_name=get_law_name_from_xml(soup) or entry.law_name,
                law_type=entry.law_type or "", effective_date=effective_date,
                category=entry.category, sector=entry.sector, cert=entry.cert,
            )
            if entry.articles:  # 일부 조문만 남기는 법령
                keep = set(entry.articles.split(","))
                chunks = [c for c in chunks if c.article_no in keep]
                if not chunks:
                    raise ValueError("남길 조문 번호를 찾지 못했습니다")
            r = store.sync_law_chunks(entry.mst_id, chunks, rebuild=rebuild)
            update_effective_date(entry.mst_id, effective_date)
            log(f"  → 추가 {r['inserted']} / 수정 {r['updated']} / 삭제 {r['deleted']} / "
                f"유지 {r['unchanged']} (시행일 {effective_date})")
            result["updated"].append(entry.law_name)
        except Exception as e:  # noqa: BLE001 — 한 법령의 실패가 나머지를 막지 않게
            log(f"  → 실패: {e}")
            result["failed"].append({"law_name": entry.law_name, "mst_id": entry.mst_id, "error": str(e)})

    if mst_id is None and laws:  # 삭제·비활성·MST 변경으로 남은 조문 정리
        store.delete_unregistered({law.mst_id for law in laws})
    return result


# ── 백그라운드 실행 ────────────────────────────────────────────────────────────
# ponytail: 상태는 프로세스 메모리 하나. 프로세스를 여러 개 띄우면 DB로 옮긴다.

_lock = threading.Lock()
_job = {"running": False, "label": "", "log": [], "result": None, "error": None}


def start_job(label: str = "", **options) -> bool:
    """sync_all을 별도 스레드로 실행 (관리자 화면·스케줄러). 이미 실행 중이면 False."""
    with _lock:
        if _job["running"]:
            return False
        _job.update(running=True, label=label, log=[], result=None, error=None)

    def log(line: str) -> None:
        _job["log"].append(line)
        logger.info(line)

    def run() -> None:
        try:
            _job["result"] = sync_all(log=log, **options)
        except Exception as e:  # noqa: BLE001
            logger.exception("법령 수집 실패")
            _job["error"] = str(e)
        finally:
            _job["running"] = False

    threading.Thread(target=run, daemon=True, name="law-sync").start()
    return True


def job_status() -> dict:
    return dict(_job, log=list(_job["log"]))
