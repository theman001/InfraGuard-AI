"""
web/admin.py — 관리자: 계정, 법령 목록, 법령 수집
"""

import logging
import os
import re
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from core.models import (
    add_law, delete_law, delete_user, get_all_laws, get_all_users, get_law_by_id, get_user_api_keys,
    reset_user_otp, update_law, update_user_role, update_user_status,
)
from core.rag import sync
from web.common import form_data, redirect, render, require_admin

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin")

_LAW_TYPES = ["법률", "대통령령", "총리령", "부령", "기타"]
_CATEGORIES = ["공통", "업종별", "인증별"]
_MODES = {"sync": ("증분 수집", {}), "force": ("전체 강제 재수집", {"force": True}),
          "rebuild": ("전체 다시 만들기", {"rebuild": True}), "single": ("재수집", {"force": True})}


# ── 계정 ──────────────────────────────────────────────────────────────────────

def _users_view(request: Request, enrol: tuple | None = None):
    return render(request, "admin_users.html", users=get_all_users(), enrol=enrol)


def _other_user(user_id: int, me: dict) -> dict:
    """본인 계정은 여기서 바꿀 수 없다 (마지막 관리자가 스스로를 잠그지 않게)."""
    if user_id == me["id"]:
        raise HTTPException(400)
    for user in get_all_users():
        if user["id"] == user_id:
            return user
    raise HTTPException(404)


@router.get("/users")
def users(request: Request, me=Depends(require_admin)):
    return _users_view(request)


@router.post("/users/{user_id}/status")
def set_status(user_id: int, me=Depends(require_admin), data=Depends(form_data)):
    _other_user(user_id, me)
    if data.get("status") not in ("active", "suspended"):
        raise HTTPException(400)
    update_user_status(user_id, data["status"])
    return redirect("/admin/users", "user_changed")


@router.post("/users/{user_id}/role")
def set_role(user_id: int, me=Depends(require_admin), data=Depends(form_data)):
    _other_user(user_id, me)
    if data.get("role") not in ("user", "admin"):
        raise HTTPException(400)
    update_user_role(user_id, data["role"])
    return redirect("/admin/users", "user_changed")


@router.post("/users/{user_id}/reset-otp")
def reset_otp(user_id: int, request: Request, me=Depends(require_admin)):
    name = _other_user(user_id, me)["username"]
    # 코드는 이 응답에만 싣는다. 화면을 옮기면 다시 볼 수 없다.
    return _users_view(request, enrol=(name, reset_user_otp(user_id)))


@router.post("/users/{user_id}/delete")
def remove(user_id: int, me=Depends(require_admin)):
    _other_user(user_id, me)
    delete_user(user_id)
    return redirect("/admin/users", "user_deleted")


# ── 법령 목록 ─────────────────────────────────────────────────────────────────

def _laws_view(request: Request, error: str = "", new: dict | None = None):
    return render(request, "admin_laws.html", error=error, new=new, laws=get_all_laws(),
                  law_types=_LAW_TYPES, categories=_CATEGORIES)


def _law_view(request: Request, law, error: str = "", warning: str = ""):
    return render(request, "admin_law.html", error=error, warning=warning, law=law,
                  law_types=_LAW_TYPES, categories=_CATEGORIES)


def _law(law_id: int):
    if law := get_law_by_id(law_id):
        return law
    raise HTTPException(404)


def _law_fields(data) -> tuple[dict, str]:
    """폼 → 저장할 값. 두 번째 값은 문제가 있을 때의 안내."""
    values = {key: data.get(key, "").strip() for key in ("law_name", "mst_id", "law_type", "category", "target")}
    error = ""
    if values["law_type"] not in _LAW_TYPES or values["category"] not in _CATEGORIES:
        error = "법령구분과 분류를 목록에서 고르세요."
    elif values["mst_id"] and not values["mst_id"].isdigit():
        error = "MST 번호는 숫자입니다."
    return values, error


def _drop_chunks(mst_id: str) -> str:
    """더 이상 검색되면 안 되는 법령의 조문 삭제. 실패하면 안내 문구."""
    try:
        from core.rag import chroma_store as store
        store.delete_by_mst_id(mst_id)
    except Exception:  # noqa: BLE001
        logger.exception("조문 삭제 실패")
        return "저장된 조문을 지우지 못했습니다. 다음 전체 수집 때 정리됩니다."
    return ""


@router.get("/laws")
def laws(request: Request, me=Depends(require_admin)):
    return _laws_view(request)


@router.post("/laws")
def create_law(request: Request, me=Depends(require_admin), data=Depends(form_data)):
    values, error = _law_fields(data)
    if not error and not (values["law_name"] and values["mst_id"]):
        error = "법령명과 MST 번호는 필수입니다."
    if not error:
        category, target = values["category"], values["target"]
        try:
            add_law(values["law_name"], values["mst_id"], values["law_type"], category,
                    target if category == "업종별" else None, target if category == "인증별" else None)
        except sqlite3.IntegrityError:
            error = "이미 등록된 MST 번호입니다."
    return _laws_view(request, error, values) if error else redirect("/admin/laws", "law_added")


@router.get("/laws/{law_id}")
def law_page(law_id: int, request: Request, me=Depends(require_admin)):
    return _law_view(request, _law(law_id))


@router.post("/laws/{law_id}")
def save_law(law_id: int, request: Request, me=Depends(require_admin), data=Depends(form_data)):
    law = _law(law_id)
    values, error = _law_fields(data)
    if error:
        return _law_view(request, law, error)
    category, mst_id = values["category"], values["mst_id"]
    sector = values["target"] if category == "업종별" else ""
    cert = values["target"] if category == "인증별" else ""
    active = "active" in data
    try:
        update_law(law_id, law_name=values["law_name"] or None, mst_id=mst_id or None, law_type=values["law_type"],
                   category=category, sector=sector, cert=cert, is_active=active)
    except sqlite3.IntegrityError:
        return _law_view(request, law, "이미 등록된 MST 번호입니다.")
    warning = ""
    if not active or (mst_id and mst_id != law.mst_id):
        warning = _drop_chunks(law.mst_id)
    elif (category, sector, cert) != (law.category, law.sector or "", law.cert or ""):
        try:
            from core.rag import chroma_store as store
            store.update_law_metadata(law.mst_id, category=category, sector=sector, cert=cert)
        except Exception:  # noqa: BLE001
            logger.exception("분류 갱신 실패")
            warning = "검색 색인의 분류를 바꾸지 못했습니다. 다음 수집 때 반영됩니다."
    return _law_view(request, _law(law_id), warning=warning) if warning else redirect("/admin/laws", "law_saved")


@router.post("/laws/{law_id}/delete")
def remove_law(law_id: int, request: Request, me=Depends(require_admin)):
    law = _law(law_id)
    warning = _drop_chunks(law.mst_id)
    delete_law(law_id)
    return _laws_view(request, warning) if warning else redirect("/admin/laws", "law_deleted")


# ── 법령 수집 ─────────────────────────────────────────────────────────────────

def _summary(job: dict) -> dict | None:
    """끝난 작업의 결과. 실패는 원인별로 묶는다 (같은 키 오류가 법령 수만큼 반복되지 않게)."""
    result = job["result"]
    if job["running"] or not result:
        return None
    reasons: dict[str, list[str]] = {}
    for failure in result["failed"]:
        reasons.setdefault(re.sub(r"^MST=\S+: ", "", failure["error"]), []).append(failure["law_name"])
    return {"updated": len(result["updated"]), "skipped": len(result["skipped"]), "failed": len(result["failed"]),
            "reasons": reasons, "all_failed": bool(reasons) and not result["updated"] and not result["skipped"]}


def _rag_view(request: Request, error: str = ""):
    try:
        from core.rag import chroma_store as store
        count = store.get_collection_count()
    except Exception:  # noqa: BLE001
        logger.exception("검색 저장소 연결 실패")
        count, error = None, error or "검색 저장소에 연결하지 못했습니다. 서버 로그를 확인하세요."
    job = sync.job_status()
    return render(request, "admin_rag.html", error=error, count=count, job=job, summary=_summary(job),
                  laws=get_all_laws(active_only=True))


@router.get("/rag")
def rag(request: Request, me=Depends(require_admin)):
    return _rag_view(request)


@router.get("/rag/status")
def rag_status(me=Depends(require_admin)):
    job = sync.job_status()
    return JSONResponse({"running": job["running"], "text": job["log"][-1] if job["log"] else "시작하는 중"})


@router.post("/rag/sync")
def rag_sync(request: Request, me=Depends(require_admin), data=Depends(form_data)):
    mode = data.get("mode", "")
    if mode not in _MODES:
        raise HTTPException(400)
    label, options = _MODES[mode]
    if mode == "single":
        law = next((law for law in get_all_laws(active_only=True) if law.mst_id == data.get("mst_id")), None)
        if not law:
            raise HTTPException(404)
        label, options = f"{law.law_name} {label}", {**options, "mst_id": law.mst_id}

    # 법령 키는 관리자의 '내 계정' 키 우선. 키 없이 시작하면 모든 법령이 실패하고, 다시 만들기는 목록까지 바뀐다.
    oc_id = get_user_api_keys(me["id"])["law_api_key"]
    configured = os.environ.get("LAW_OC_ID", "").strip()
    if not oc_id and configured in ("", "your_law_oc_id_here"):
        return _rag_view(request, "국가법령 API 키가 없습니다. '내 계정'에서 등록하거나 .env의 LAW_OC_ID를 설정하세요.")
    if not sync.start_job(label, oc_id=oc_id, **options):
        return _rag_view(request, "이미 수집이 진행 중입니다.")
    return redirect("/admin/rag")
