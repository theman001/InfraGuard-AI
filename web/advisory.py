"""
web/advisory.py — 새 자문, 회사 컨텍스트 템플릿, 자문 기록·보고서, 법령 검색
"""

import json
import logging
from datetime import date
from math import ceil
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from core import jobs
from core.advisor.prompt_builder import TEMPLATE_FIELDS
from core.citations import find_article
from core.models import (
    create_template, delete_report, delete_template, get_report_by_id, get_reports_by_user, get_template_by_id,
    get_templates_by_user, get_user_api_keys, search_reports, update_template,
)
from core.pdf_export import generate_report_pdf
from web.common import form_data, redirect, render, require_user, templates

logger = logging.getLogger(__name__)
router = APIRouter()

_PAGE_SIZE = 20
_MAX_TEXT = 10_000
_SECTORS = ["금융/핀테크", "의료/헬스케어", "제조", "공공/공급망", "유통/이커머스", "IT/소프트웨어"]
_CERTS = ["ISMS-P", "ISO27001"]
_ENV_HEAD, _QUERY_HEAD = "[현재 상황]\n", "[자문 요청]\n"


def _day(value: str) -> str:
    """"20260101" → "2026-01-01"."""
    value = value or ""
    return f"{value[:4]}-{value[4:6]}-{value[6:]}" if len(value) == 8 and value.isdigit() else value


templates.env.filters["day"] = _day


def _load_dict(text: str | None) -> dict:
    """저장된 JSON 객체. 비었거나 손상됐으면 빈 dict."""
    try:
        value = json.loads(text or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _items(items_json: str | None) -> dict:
    """템플릿·snapshot의 {항목: {value, enabled}}. 모양이 다른 값은 버린다."""
    return {key: item for key, item in _load_dict(items_json).items() if isinstance(item, dict)}


def _tags(items_json: str | None) -> list[str]:
    """템플릿·snapshot에서 '사용'으로 둔 항목을 "이름: 값"으로."""
    items = _items(items_json)
    return [f"{label}: {item.get('value', '-')}" for key, label, _ in TEMPLATE_FIELDS
            if (item := items.get(key)) and item.get("enabled", True)]


def _values(items_json: str) -> dict:
    """프롬프트에 넣을 {항목: 값}."""
    return {key: item["value"] for key, item in _items(items_json).items()
            if item.get("enabled", True) and "value" in item}


def _build_prompt(env_context: str, query: str) -> str:
    head = f"{_ENV_HEAD}{env_context}\n\n" if env_context else ""
    return f"{head}{_QUERY_HEAD}{query}"


def _split_prompt(prompt: str | None) -> tuple[str, str]:
    """저장된 요청 원문 → (현재 상황, 자문 요청)."""
    prompt = prompt or ""
    if prompt.startswith(_ENV_HEAD):
        env, _, query = prompt.removeprefix(_ENV_HEAD).partition(f"\n\n{_QUERY_HEAD}")
        return env, query
    return "", prompt.removeprefix(_QUERY_HEAD)


def _own_template(template_id, user: dict) -> dict:
    found = get_template_by_id(int(template_id)) if str(template_id).isdigit() else None
    if not found or found["user_id"] != user["id"]:
        raise HTTPException(404)
    return found


def _own_report(report_id: int, user: dict) -> dict:
    found = get_report_by_id(report_id)
    if not found or found["user_id"] != user["id"]:
        raise HTTPException(404)
    return found


# ── 새 자문 ───────────────────────────────────────────────────────────────────

def _advice_view(request: Request, user: dict, *, error: str = "", env: str = "", query: str = "",
                 selected: str = "", history: bool = False, fixed: bool = False):
    """fixed: 주소로 지정한 값이라 브라우저에 남은 초안보다 우선한다."""
    mine = get_templates_by_user(user["id"])
    job = jobs.status(user["id"])
    return render(request, "advice.html", error=error, env=env, query=query, selected=selected, history=history,
                  fixed=fixed, running=bool(job and job["running"]),
                  has_key=bool(get_user_api_keys(user["id"])["llm_api_key"]),
                  my_templates=[{**t, "tags": _tags(t["items"])} for t in mine])


@router.get("/advice")
def advice_page(request: Request, user=Depends(require_user)):
    params = request.query_params
    if source := params.get("from"):
        report = _own_report(int(source) if source.isdigit() else 0, user)
        env, query = _split_prompt(report["prompt"])
        return _advice_view(request, user, env=env, query=query, selected=str(report["template_id"] or ""),
                            fixed=True)
    if chosen := params.get("template"):
        return _advice_view(request, user, selected=chosen, fixed=True)
    job = jobs.status(user["id"])
    if job and (job["error"] or job["cancelled"]):  # 실패·취소한 입력은 잃지 않는다
        env, query = _split_prompt(job["save"]["prompt"])
        return _advice_view(request, user, env=env, query=query, selected=str(job["save"]["template_id"] or ""))
    return _advice_view(request, user)


@router.post("/advice")
def request_advice(request: Request, user=Depends(require_user), data=Depends(form_data)):
    env = data.get("env_context", "").replace("\r\n", "\n").strip()
    query = data.get("user_query", "").replace("\r\n", "\n").strip()
    selected = data.get("template_id", "")
    template = _own_template(selected, user) if selected else None
    history = "history" in data
    keys = get_user_api_keys(user["id"])

    error = ""
    if not query:
        error = "자문 요청 내용을 입력하세요."
    elif len(query) > _MAX_TEXT or len(env) > _MAX_TEXT:
        error = f"입력은 항목당 {_MAX_TEXT:,}자까지입니다."
    elif not keys["llm_api_key"]:
        error = "Claude API 키가 없습니다. '내 계정'에서 등록하세요."
    if error:
        return _advice_view(request, user, error=error, env=env, query=query, selected=selected,
                            history=history, fixed=True)

    jobs.start(user["id"], {
        "template": _values(template["items"]) if template else None,
        "env_context": env,
        "user_query": query,
        "history_list": [{"id": r["id"], "summary": r["summary"] or ""}
                         for r in get_reports_by_user(user["id"], limit=20)],
        "history_mode": "ON" if history else "OFF",
        "claude_api_key": keys["llm_api_key"],
        "law_api_key": keys["law_api_key"],
    }, {
        "template_id": template["id"] if template else None,
        "template_snapshot": template["items"] if template else None,
        "prompt": _build_prompt(env, query),
    })
    return redirect("/advice/job")  # 이미 만드는 중이면 그 작업의 진행 화면


@router.get("/advice/job")
def job_page(request: Request, user=Depends(require_user)):
    job = jobs.status(user["id"])
    if job and job["report_id"]:
        return redirect(f"/reports/{job['report_id']}", "advice_done")
    if not job or job["cancelled"]:
        return redirect("/advice")
    return render(request, "job.html", job=job)


@router.get("/advice/job/status")
def job_status(user=Depends(require_user)):
    job = jobs.status(user["id"])
    return JSONResponse({"running": bool(job and job["running"]), "text": job["step"] if job else ""})


@router.post("/advice/job/cancel")
def job_cancel(user=Depends(require_user)):
    jobs.cancel(user["id"])
    return redirect("/advice")


# ── 템플릿 ────────────────────────────────────────────────────────────────────

def _template_view(request: Request, template_id: int | None, name: str, items: dict, error: str = ""):
    fields = [{"key": key, "label": label, "choices": choices,
               "value": items.get(key, {}).get("value", choices[0]),
               "enabled": items.get(key, {}).get("enabled", True)}
              for key, label, choices in TEMPLATE_FIELDS]
    return render(request, "template_form.html", error=error, template_id=template_id, name=name, fields=fields)


def _save_template(request: Request, user: dict, data, existing: dict | None):
    name = data.get("name", "").strip()
    items = {key: {"value": data.get(key) if data.get(key) in choices else choices[0],
                   "enabled": f"use_{key}" in data}
             for key, _, choices in TEMPLATE_FIELDS}
    template_id = existing["id"] if existing else None
    others = {t["template_name"] for t in get_templates_by_user(user["id"]) if t["id"] != template_id}
    error = ("템플릿 이름을 입력하세요." if not name else "이름은 50자까지입니다." if len(name) > 50
             else "같은 이름의 템플릿이 있습니다." if name in others else "")
    if error:
        return _template_view(request, template_id, name, items, error)
    items_json = json.dumps(items, ensure_ascii=False)
    if existing:
        update_template(template_id, template_name=name, items=items_json)
    else:
        template_id = create_template(user["id"], name, items_json)["id"]
    return redirect(f"/advice?template={template_id}")


@router.get("/templates/new")
def new_template(request: Request, user=Depends(require_user)):
    return _template_view(request, None, "", {})


@router.get("/templates/{template_id}/edit")
def edit_template(template_id: int, request: Request, user=Depends(require_user)):
    found = _own_template(template_id, user)
    return _template_view(request, template_id, found["template_name"], _items(found["items"]))


@router.post("/templates")
def create(request: Request, user=Depends(require_user), data=Depends(form_data)):
    return _save_template(request, user, data, None)


@router.post("/templates/{template_id}")
def update(template_id: int, request: Request, user=Depends(require_user), data=Depends(form_data)):
    return _save_template(request, user, data, _own_template(template_id, user))


@router.post("/templates/{template_id}/delete")
def remove_template(template_id: int, user=Depends(require_user), data=Depends(form_data)):
    _own_template(template_id, user)
    delete_template(template_id, delete_reports=data.get("scope") == "all")
    return redirect("/advice", "template_deleted")


# ── 자문 기록 ─────────────────────────────────────────────────────────────────

def _template_label(snapshot: str | None) -> str:
    if not snapshot:
        return "-"
    sector = _load_dict(snapshot).get("sector")
    if isinstance(sector, dict) and sector.get("enabled"):
        return sector.get("value", "-")
    return "템플릿 사용"


def _date(value: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return ""


@router.get("/reports")
def report_list(request: Request, user=Depends(require_user)):
    params = request.query_params
    filters = {"keyword": params.get("q", "").strip(), "date_from": _date(params.get("from", "")),
               "date_to": _date(params.get("to", "")), "gray_only": params.get("gray") == "1"}
    total = search_reports(user["id"], limit=0)[1]
    matched = search_reports(user["id"], **filters, limit=0)[1]
    pages = max(1, ceil(matched / _PAGE_SIZE))
    page = params.get("page", "")
    page = min(max(int(page), 1), pages) if page.isdigit() else 1
    rows, _ = search_reports(user["id"], **filters, limit=_PAGE_SIZE, offset=(page - 1) * _PAGE_SIZE)
    for row in rows:
        row["template"] = _template_label(row["template_snapshot"])
    link = "/reports?" + "".join(f"{key}={quote(params[key])}&" for key in ("q", "from", "to", "gray") if params.get(key))
    return render(request, "reports.html", rows=rows, total=total, matched=matched, page=page, pages=pages,
                  filters=filters, link=link)


def _as_list(value, kind) -> list:
    items = [item for item in value if isinstance(item, kind)] if isinstance(value, list) else []
    if kind is dict:  # 법령·판례 항목의 칸은 모두 글자. 빈 값(null)은 없는 칸으로 둔다
        items = [{key: str(v) for key, v in item.items() if v is not None} for item in items]
    return items


def _result(report: dict) -> dict:
    """저장된 결과. 어긋난 형식을 여기서 맞춰, 화면과 PDF가 같은 값을 받는다. 손상됐으면 빈 dict."""
    result = _load_dict(report["result"])
    if not result:
        return {}
    for key, kind in (("applicable_laws", dict), ("precedents", dict), ("gray_areas", str),
                      ("similar_history", int), ("failed_searches", str)):
        result[key] = _as_list(result.get(key), kind)
    for key in ("summary", "conclusion"):
        result[key] = str(result.get(key) or "")
    return result


def _with_original(law: dict) -> dict:
    try:
        original = find_article(str(law.get("law_name", "")), str(law.get("article", "")))
    except Exception:  # noqa: BLE001 — 벡터 DB가 잠시 안 되면 원문 없이 보여 준다
        logger.warning("조문 원문을 찾지 못함", exc_info=True)
        return {**law, "original": None, "unchecked": True}
    return {**law, "original": original, "unchecked": False}


@router.get("/reports/{report_id}")
def report_page(report_id: int, request: Request, user=Depends(require_user)):
    report = _own_report(report_id, user)
    result = _result(report)
    similar = []
    for rid in dict.fromkeys(result.get("similar_history", [])):
        other = get_report_by_id(rid)
        if rid != report_id and other and other["user_id"] == user["id"]:
            similar.append(other)
    env, query = _split_prompt(report["prompt"])
    return render(
        request, "report.html", report=report, result=result, similar=similar, env=env, query=query,
        tags=_tags(report["template_snapshot"]),
        laws=[_with_original(law) for law in result.get("applicable_laws", [])],
        precedents=result.get("precedents", []),
        gray=result.get("gray_areas", []),
        failed=result.get("failed_searches", []),
        error="" if result else "보고서 데이터가 손상됐습니다.",
    )


@router.get("/reports/{report_id}/pdf")
def report_pdf(report_id: int, user=Depends(require_user)):
    report = _own_report(report_id, user)
    name = quote(f"법률자문보고서_{(report['created_at'] or '')[:10]}.pdf")
    pdf = generate_report_pdf(report, _result(report), context=_tags(report["template_snapshot"]))
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{name}"})


@router.post("/reports/{report_id}/delete")
def remove_report(report_id: int, user=Depends(require_user)):
    _own_report(report_id, user)
    delete_report(report_id)
    return redirect("/reports", "report_deleted")


# ── 법령 검색 ─────────────────────────────────────────────────────────────────

@router.get("/search")
def search_page(request: Request, user=Depends(require_user)):
    params = request.query_params
    query = params.get("q", "").strip()[:1000]
    sector = params.get("sector", "") if params.get("sector") in _SECTORS else ""
    cert = params.get("cert", "") if params.get("cert") in _CERTS else ""
    n = params.get("n", "")
    n = min(max(int(n), 1), 20) if n.isdigit() else 5
    results, count, error = None, None, ""
    try:
        from core.rag import chroma_store as store  # 임베딩 모델은 처음 검색할 때 읽는다
        if query:
            results = store.search(query=query, n_results=n, sector=sector or None, cert=cert or None)
        else:
            count = store.get_collection_count()
    except Exception:  # noqa: BLE001
        logger.exception("법령 검색 실패")
        error = "검색 저장소에 연결하지 못했습니다. 서버 로그를 확인하세요."
    return render(request, "search.html", error=error, q=query, sector=sector, cert=cert, n=n,
                  sectors=_SECTORS, certs=_CERTS, results=results, count=count)
