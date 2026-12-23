"""
web/admin.py — 관리자: 계정
"""

from fastapi import APIRouter, Depends, HTTPException, Request

from core.models import delete_user, get_all_users, reset_user_otp, update_user_role, update_user_status
from web.common import form_data, redirect, render, require_admin

router = APIRouter(prefix="/admin")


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
