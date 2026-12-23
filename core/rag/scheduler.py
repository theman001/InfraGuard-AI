"""
core/rag/scheduler.py — APScheduler 기반 법령 자동 업데이트

스케줄: 매월 1일 02:00
동작: core.rag.sync.start_job (시행일이 바뀐 법령만 증분 동기화. 관리자 화면의 수집과 겹치지 않는다)
"""

import logging

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from core.rag.sync import start_job

logger = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None


def start_scheduler() -> None:
    """앱 시작 시 호출. 매월 1일 02:00에 증분 수집."""
    global _scheduler
    if _scheduler and _scheduler.running:
        return

    _scheduler = BackgroundScheduler(timezone="Asia/Seoul")
    _scheduler.add_job(
        func     = start_job,
        args     = ["예약 수집"],
        trigger  = CronTrigger(day=1, hour=2, minute=0, timezone="Asia/Seoul"),
        id       = "monthly_law_sync",
        name     = "월 1회 법령 자동 업데이트",
        replace_existing = True,
    )
    _scheduler.start()
    logger.info("[scheduler] 스케줄러 시작 — 매월 1일 02:00 실행")
