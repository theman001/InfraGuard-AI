"""
core/jobs.py — 자문 생성 백그라운드 작업 (사용자당 1건)

화면을 옮기거나 새로고침해도 생성은 계속되고, 끝나면 바로 보고서로 저장한다.
# ponytail: 상태는 프로세스 메모리. 컨테이너가 다시 뜨면 진행 중이던 작업은 사라진다.
"""

import json
import logging
import threading

import anthropic

from core.advisor.claude_client import generate_advisory
from core.models import create_report, get_template_by_id

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_jobs: dict[int, dict] = {}


class _Cancelled(Exception):
    pass


def start(user_id: int, request: dict, save: dict) -> bool:
    """
    Args:
        request: generate_advisory 인자
        save:    보고서에 남길 제출 시점의 값 {template_id, template_snapshot, prompt}

    Returns:
        이미 만들고 있으면 False.
    """
    with _lock:
        current = _jobs.get(user_id)
        if current and current["running"]:
            return False
        job = _jobs[user_id] = {"running": True, "cancelled": False, "step": "시작하는 중", "report_id": None,
                                "error": "", "save": save}
    threading.Thread(target=_run, args=(user_id, job, request), daemon=True, name="advisory").start()
    return True


def status(user_id: int) -> dict | None:
    job = _jobs.get(user_id)
    return dict(job) if job else None


def cancel(user_id: int) -> None:
    """지금 나가 있는 API 호출은 끝까지 가지만, 다음 호출은 하지 않고 결과도 저장하지 않는다."""
    with _lock:
        if (job := _jobs.get(user_id)) and job["running"]:
            job.update(running=False, cancelled=True)


def _run(user_id: int, job: dict, request: dict) -> None:
    def step(text: str) -> None:
        if job["cancelled"]:
            raise _Cancelled
        job["step"] = text

    try:
        result = generate_advisory(**request, on_step=step)
        step("저장하는 중")
        save = dict(job["save"])
        if save["template_id"] and not get_template_by_id(save["template_id"]):
            save["template_id"] = None  # 생성하는 동안 템플릿이 삭제됨. 당시 값은 snapshot에 남는다
        job["report_id"] = create_report(user_id=user_id, summary=result.get("summary", ""),
                                         result=json.dumps(result, ensure_ascii=False), **save)["id"]
    except _Cancelled:
        pass
    except Exception as e:  # noqa: BLE001
        logger.exception("자문 생성 실패")
        job["error"] = _explain(e)
    finally:
        job["running"] = False


def _explain(error: Exception) -> str:
    """화면에 보여 줄 문구. 원문(키·내부 경로가 섞일 수 있음)은 서버 로그에만 남긴다."""
    if isinstance(error, anthropic.AuthenticationError):
        return "Claude API가 키를 거부했습니다. '내 계정'에서 키를 확인하세요."
    if isinstance(error, anthropic.PermissionDeniedError):
        return "이 Claude API 키에는 권한이 없습니다. Claude 콘솔에서 확인하세요."
    if isinstance(error, anthropic.APIConnectionError):
        return "Claude API에 연결하지 못했습니다. 네트워크를 확인하고 다시 시도하세요."
    if isinstance(error, anthropic.APIStatusError):
        return f"Claude API 오류({error.status_code})가 났습니다. 잠시 후 다시 시도하세요."
    if isinstance(error, RuntimeError):
        return str(error).split("\n")[0]  # claude_client가 만든 안내 문구 (둘째 줄부터는 모델 원문)
    return "자문을 만들지 못했습니다. 서버 로그를 확인하세요."
