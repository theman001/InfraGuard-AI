"""
test/test_app.py — 자문 흐름·화면 기능 결함 회귀 검사 (REVIEW.md A4, A5, B1, B4~B6, O2, O5)

test_critical.py의 환경(임시 DB·Chroma, 임베딩 대역)을 그대로 쓴다. Claude API는 대역이다.
실행: python -B test/test_app.py
"""

import json
import re
import sys
import threading
import time
import types
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import TestCase
from xml.etree import ElementTree

from test_critical import (  # noqa: I001 — 먼저 import해야 환경이 설정된다
    TMP, alerts, field, fresh_db, run_tests, tool_executor,
)
from test_rag import chunk, cs, fresh
from test_security import new_visitor, signed_in

from core.advisor import claude_client as cc

ns = types.SimpleNamespace


def answer(**fields) -> str:
    base = {key: [] for key in cc._REQUIRED_KEYS}
    base.update(summary="요약", conclusion="결론")
    base.update(fields)
    return json.dumps(base, ensure_ascii=False)


def said(text: str):
    return ns(stop_reason="end_turn", usage=None, content=[ns(type="text", text=text)])


def used(name: str):
    return ns(stop_reason="tool_use", usage=None,
              content=[ns(type="tool_use", name=name, input={}, id="t1")])


def advise(replies: list, tool=lambda *a, **k: "결과", **kwargs):
    """가짜 Claude로 generate_advisory 실행. (결과, 요청 목록, 클라이언트 인자)를 반환."""
    requests, client_kwargs, queue = [], {}, list(replies)

    class FakeClaude:
        def __init__(self, **kw):
            client_kwargs.update(kw)
            self.messages = self.beta = self

        def create(self, **kw):
            history = kw["messages"]
            uses_tools = any(getattr(b, "type", None) == "tool_use"
                             for m in history if isinstance(m["content"], list) for b in m["content"])
            if uses_tools and not kw.get("tools"):
                raise ValueError("400: Requests which include tool_use blocks must define tools")
            requests.append(dict(kw, messages=list(history)))
            return queue.pop(0)

    real = cc.anthropic.Anthropic, cc.execute_tool
    cc.anthropic.Anthropic, cc.execute_tool = FakeClaude, tool
    try:
        args = {"template": None, "env_context": "", "user_query": "q", "history_list": []}
        args.update(kwargs)
        return cc.generate_advisory(claude_api_key="k", **args), requests, client_kwargs
    finally:
        cc.anthropic.Anthropic, cc.execute_tool = real


def save_report(user_id: int, summary: str, gray: bool = False) -> dict:
    from core import models
    return models.create_report(user_id, None, None, summary, f"[자문 요청]\n{summary}",
                                answer(summary=summary, gray_areas=["g"] if gray else []))


# ── A5: 응답 재시도·형식 ──────────────────────────────────────────────────────

def test_retry_after_bad_json_works_after_a_tool_call():
    result, requests, _ = advise([used("rag_search"), said("설명만 있는 답"), said(answer())])
    assert result["summary"] == "요약"
    assert requests[-1]["tool_choice"] == {"type": "none"}, "재시도에서 도구를 또 부를 수 있음"


def test_wrongly_typed_fields_are_not_accepted():
    bad = answer(similar_history=[{"id": 1}], applicable_laws="없음")
    result, requests, _ = advise([said(bad), said(answer())])
    assert len(requests) == 2 and result["similar_history"] == [], result
    try:
        advise([said(bad), said(bad)])
    except RuntimeError:
        return
    raise AssertionError("형식이 틀린 응답을 그대로 사용함")


def test_missing_values_are_normalised():
    result, requests, _ = advise([said(answer(conclusion=None, precedents=None))])
    assert len(requests) == 1 and result["conclusion"] == "" and result["precedents"] == []


# ── 모델: claude-sonnet-5-6 ───────────────────────────────────────────────────

def test_requests_use_sonnet_5_6_with_room_for_thinking():
    _, requests, _ = advise([said(answer())])
    req = requests[0]
    assert req["model"] == "claude-sonnet-5-6", req["model"]
    assert req.get("output_config") == {"effort": "medium"}, "effort를 정하지 않음"
    assert req["max_tokens"] >= 16000, "thinking이 출력 한도를 함께 쓴다"
    assert req.get("fallbacks") == "default" and "server-side-fallback-2026-07-01" in req.get("betas", []), \
        "거절됐을 때 대체 모델이 없음"


def test_retry_sends_the_last_reply_unchanged():
    reply = said("설명만 있는 답")
    reply.content.insert(0, ns(type="thinking", thinking="", signature="sig"))
    _, requests, _ = advise([reply, said(answer())])
    assert requests[-1]["messages"][-2]["content"] == reply.content, "thinking 블록을 빼면 API가 거부함"


def test_refusal_and_truncation_are_explained():
    for reason, word in (("refusal", "거절"), ("max_tokens", "길이")):
        cut = ns(stop_reason=reason, usage=None, content=[])
        try:
            advise([cut, cut])
        except RuntimeError as e:
            assert word in str(e), f"{reason}: {e}"
        else:
            raise AssertionError(f"{reason}를 정상 응답으로 처리함")


def test_missing_token_counts_do_not_break_the_answer():
    """SDK의 사용량 필드는 null일 수 있다."""
    reply = said(answer())
    reply.usage = ns(input_tokens=1, output_tokens=1, cache_creation_input_tokens=None, cache_read_input_tokens=None)
    assert advise([reply])[0]["summary"] == "요약"


# ── 화면 검사 헬퍼 ────────────────────────────────────────────────────────────

@contextmanager
def advisor(fake):
    """백그라운드 작업이 부르는 generate_advisory를 대역으로 바꾼다."""
    from core import jobs
    real, jobs.generate_advisory = jobs.generate_advisory, fake
    try:
        yield
    finally:
        jobs.generate_advisory = real


def wait_job(user_id: int) -> dict:
    from core import jobs
    for _ in range(300):
        state = jobs.status(user_id)
        if not state or not state["running"]:
            return state
        time.sleep(0.02)
    raise AssertionError("자문 작업이 끝나지 않음")


def with_key(name: str = "alice"):
    from core import models
    user, v = signed_in(name)
    models.update_user_api_keys(user["id"], llm_api_key="sk-test")
    return user, v


def ask(v, query: str = "질문", **extra):
    return v.post("/advice", data={"user_query": query, "env_context": "", "template_id": "", **extra})


def template(user_id: int, name: str = "본사", sector: str = "IT/소프트웨어") -> dict:
    from core import models
    return models.create_template(user_id, name, json.dumps(
        {"sector": {"value": sector, "enabled": True}, "size": {"value": "대기업", "enabled": False}}))


def reports_of(user_id: int) -> list[dict]:
    from core import models
    return models.get_reports_by_user(user_id)


# ── A4: 검색 실패 알림 ────────────────────────────────────────────────────────

def test_failed_searches_are_shown_to_the_user():
    result, *_ = advise([used("search_decisions"), said(answer())], tool=lambda *a, **k: "[ERROR] down")
    assert result.get("failed_searches") == ["판례"], result.get("failed_searches")
    fresh_db()
    user, v = with_key()
    with advisor(lambda **kw: result):
        page = ask(v)
        wait_job(user["id"])
    page = v.get("/advice/job")
    assert page.url.path == f"/reports/{reports_of(user['id'])[0]['id']}", "완료 후 보고서로 가지 않음"
    assert any("판례 검색에 실패" in a for a in alerts(page, "warn")), alerts(page, "warn")


# ── B1: 과거 이력 ─────────────────────────────────────────────────────────────

def test_history_context_keeps_the_newest_entries():
    newest_first = [{"id": i, "summary": f"s{i}"} for i in range(150, 0, -1)]
    _, requests, _ = advise([said(answer())], history_list=newest_first)
    prompt = requests[0]["messages"][0]["content"]
    assert "id=150:" in prompt and "id=1:" not in prompt, "오래된 이력이 전달됨"


def test_dashboard_sends_the_newest_reports():
    fresh_db()
    user, v = with_key()
    ids = [save_report(user["id"], f"r{i}")["id"] for i in range(105)]
    seen = {}

    def fake(**kwargs):
        seen.update(kwargs)
        return json.loads(answer())

    with advisor(fake):
        ask(v, history="on")
        wait_job(user["id"])
    sent = [h["id"] for h in seen["history_list"]]
    assert sent[0] == ids[-1] and ids[0] not in sent, f"최신 {sent[:2]}…"
    assert seen["history_mode"] == "ON" and seen["claude_api_key"] == "sk-test"


# ── B4: PDF ───────────────────────────────────────────────────────────────────

def test_pdf_is_created_from_unbalanced_markdown():
    from core.pdf_export import generate_report_pdf
    text = "**굵게 *겹침** 어긋남*"
    result = json.loads(answer(conclusion=text, gray_areas=[text], failed_searches=["판례"],
                               applicable_laws=[{"law_name": text, "article": "", "content": text}],
                               precedents=[{"case_no": text, "summary": text, "relevance": text}]))
    pdf = generate_report_pdf({"created_at": "2026-01-01", "prompt": text}, result)
    assert pdf.startswith(b"%PDF")


def pdf_texts(items):
    """PDF에 그리려는 글자들. 표는 (행 목록)으로 따로 담는다."""
    texts, tables = [], []
    for item in items:
        if isinstance(item, list):
            inner = pdf_texts(item)
        elif hasattr(item, "_cellvalues"):
            tables.append(item._cellvalues)
            inner = pdf_texts([cell for row in item._cellvalues for cell in row])
        else:
            texts += [item.getPlainText()] if hasattr(item, "getPlainText") else []
            continue
        texts += inner[0]
        tables += inner[1]
    return texts, tables


def test_pdf_has_the_company_context_and_real_tables():
    from core import models, pdf_export
    fresh_db()
    user, v = signed_in()
    log_lines = "| GET /a 200\n| GET /b 500"
    result = answer(conclusion="| 대상 | 기간 |\n|---|:--:|\n| 일반 | 1년 |\n| 5만 명 이상 | **2년** |")
    snapshot = json.dumps({"sector": {"value": "IT/소프트웨어", "enabled": True}})
    rid = models.create_report(user["id"], None, snapshot, "s", log_lines, result)["id"]
    story, real = [], pdf_export.SimpleDocTemplate.build
    pdf_export.SimpleDocTemplate.build = lambda self, flowables, *a, **k: story.extend(flowables)
    try:
        assert v.get(f"/reports/{rid}/pdf").status_code == 200
    finally:
        pdf_export.SimpleDocTemplate.build = real
    texts, tables = pdf_texts(story)
    assert "업종: IT/소프트웨어" in "\n".join(texts), "회사 컨텍스트가 PDF에 없음"
    assert any(len(t) == 3 and len(t[0]) == 2 for t in tables), "마크다운 표가 표로 그려지지 않음"
    assert not any("---" in t for t in texts)
    assert any("| GET /a 200" in t for t in texts), "표가 아닌 '|' 줄은 그대로 둔다"


def test_pdf_warning_box_holds_every_item_under_one_heading():
    from core import pdf_export
    story, real = [], pdf_export.SimpleDocTemplate.build
    pdf_export.SimpleDocTemplate.build = lambda self, flowables, *a, **k: story.extend(flowables)
    try:
        pdf_export.generate_report_pdf({"created_at": "2026-01-01"},
                                       json.loads(answer(gray_areas=["첫째 사유", "둘째 사유"])))
    finally:
        pdf_export.SimpleDocTemplate.build = real
    texts, _ = pdf_texts(story)
    assert sum("불확실 영역" in t for t in texts) == 1, "제목이 두 번 나옴"
    boxed = [f.getPlainText() for f in story if getattr(getattr(f, "style", None), "backColor", None)]
    assert len(boxed) == 1 and all(x in boxed[0] for x in ("첫째 사유", "둘째 사유", "전문가")), boxed
    long = json.loads(answer(gray_areas=["아주 긴 사유 " * 300] * 10))  # 여러 쪽에 걸친다
    assert pdf_export.generate_report_pdf({"created_at": "2026-01-01"}, long).startswith(b"%PDF")


def test_pdf_section_heading_stays_with_its_text():
    # 회색지대 제목만 앞 쪽 바닥에 남고 상자는 다음 쪽으로 넘어갔다
    from core import pdf_export
    real, drawn = pdf_export.SimpleDocTemplate, []

    class Recording(real):
        def afterFlowable(self, flowable):
            if hasattr(flowable, "getPlainText"):
                drawn.append((self.page, flowable.getPlainText()))

    pdf_export.SimpleDocTemplate = Recording
    try:
        for filler in range(60):  # 제목이 쪽 바닥에 걸리는 길이를 훑는다
            drawn.clear()
            result = answer(conclusion="\n".join(["줄"] * filler), gray_areas=["사유 " * 40] * 8)
            pdf_export.generate_report_pdf({"created_at": "2026-01-01"}, json.loads(result))
            at = next(i for i, (_, text) in enumerate(drawn) if "불확실 영역" in text)
            assert drawn[at][0] == drawn[at + 1][0], f"결론 {filler}줄: 제목 {drawn[at][0]}쪽, 내용 {drawn[at + 1][0]}쪽"
    finally:
        pdf_export.SimpleDocTemplate = real


def test_pages_have_a_tab_icon():
    # 리뉴얼 때 빈 아이콘(data:,)이 되어 탭 아이콘이 사라졌다
    fresh_db()
    visitor = new_visitor()
    href = re.search(r'<link rel="icon" href="([^"]*)"', visitor.get("/login").text).group(1)
    assert href.startswith("/static/"), f"아이콘 파일이 없음: {href!r}"
    icon = visitor.get(href)
    assert icon.status_code == 200 and "svg" in icon.headers["content-type"], (icon.status_code, icon.headers)
    assert "⚖" in ElementTree.fromstring(icon.content).findtext("{http://www.w3.org/2000/svg}text")


def test_pdf_bold_uses_the_bold_font_file():
    import shutil
    import reportlab
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Paragraph
    from core import pdf_export
    fonts = Path(reportlab.__file__).parent / "fonts"
    regular = Path(TMP) / "NanumGothic.ttf"
    shutil.copy(fonts / "Vera.ttf", regular)
    shutil.copy(fonts / "VeraBd.ttf", Path(TMP) / "NanumGothicBold.ttf")
    saved = pdf_export._FONT_CANDIDATES, pdf_export._FONT_NAME, pdf_export._REGISTERED
    pdf_export._FONT_CANDIDATES, pdf_export._FONT_NAME, pdf_export._REGISTERED = [str(regular)], "BoldTest", False
    try:
        pdf_export._register()
        frags = Paragraph("<b>x</b>", ParagraphStyle("t", fontName="BoldTest")).frags
        assert frags[0].fontName == "BoldTest-Bold", frags[0].fontName
    finally:
        pdf_export._FONT_CANDIDATES, pdf_export._FONT_NAME, pdf_export._REGISTERED = saved


# ── B5: MCP 응답 없음 ─────────────────────────────────────────────────────────

def test_silent_mcp_process_times_out():
    silent = "import sys,time; sys.stderr.write('booting'); sys.stderr.flush(); time.sleep(60)"
    saved = {k: getattr(tool_executor, k, None) for k in ("_MCP_URL", "_MCP_CMD", "_MCP_INIT_TIMEOUT")}
    tool_executor._MCP_URL, tool_executor._MCP_CMD = "", [sys.executable, "-c", silent]
    tool_executor._MCP_INIT_TIMEOUT = 2
    out = []
    worker = threading.Thread(target=lambda: out.append(tool_executor.execute_tool("search_decisions", {})),
                              daemon=True)
    try:
        started = time.time()
        worker.start()
        worker.join(30)
        assert out, f"{time.time() - started:.0f}초가 지나도 돌아오지 않음"
        assert out[0].startswith("[ERROR]") and "booting" in out[0], out[0]
    finally:
        for key, value in saved.items():
            setattr(tool_executor, key, value)


# ── B6: 템플릿 항목 이름·법령 분류 ────────────────────────────────────────────

def test_every_template_field_has_a_korean_label():
    from core.advisor.prompt_builder import build_user_prompt
    keys = ("size", "sector", "cert", "privacy", "employees", "privacy_scale", "overseas", "listed", "data_type")
    prompt = build_user_prompt({k: "값" for k in keys}, "", "q", [], "OFF")
    raw = [k for k in keys if f"{k}:" in prompt]
    assert not raw, f"영문 키가 그대로 전달됨: {raw}"


# ── 오늘 날짜·실패 로그 ───────────────────────────────────────────────────────

def test_the_request_tells_claude_todays_date():
    # 날짜를 모르면 이미 시행 중인 개정 조문을 시행 전처럼 쓴다
    from core.advisor.prompt_builder import load_prompt
    kst = timezone(timedelta(hours=9))
    before = datetime.now(kst)
    _, requests, _ = advise([said(answer())])
    after = datetime.now(kst)
    prompt = requests[0]["messages"][0]["content"]
    assert any(f"[오늘 날짜]\n{day:%Y-%m-%d}" in prompt for day in (before, after)), prompt[:80]
    assert "[오늘 날짜]" in load_prompt("system_prompt.md")


def test_failed_and_cut_tool_results_are_logged():
    # 보고서의 경고만으로는 어떤 호출이 실패했는지 알 수 없었다
    calls = ns(stop_reason="tool_use", usage=None, content=[
        ns(type="tool_use", name="get_decision_text", input={"domain": "precedent", "id": "2015다1"}, id="a"),
        ns(type="tool_use", name="rag_search", input={"query": "비밀 질문"}, id="b")])
    results = {"get_decision_text": "[ERROR] 원문 없음\n키 test-oc", "rag_search": "가" * 7000}
    with TestCase().assertLogs(cc.__name__, "WARNING") as logs:
        advise([calls, said(answer())], tool=lambda name, *a, **k: results[name])
    text = "\n".join(logs.output)
    assert all(part in text for part in ("get_decision_text", "2015다1", "원문 없음")), text
    assert "rag_search" in text and "7000" in text, "잘린 결과가 로그에 없음"
    assert "test-oc" not in text, "법령 API 키가 로그에 남음"
    assert "비밀 질문" not in text, "검색어가 로그에 남음"


# ── O2: 호출 비용 ─────────────────────────────────────────────────────────────

def test_requests_are_cached_and_retried_by_one_layer_only():
    _, requests, client_kwargs = advise([said(answer())])
    assert requests[0].get("cache_control") == {"type": "ephemeral"}, "대화 본문이 캐시되지 않음"
    assert client_kwargs.get("max_retries"), "재시도 횟수를 SDK 한 곳에서 정하지 않음"
    calls = []

    class Limited(Exception):
        pass

    class FakeClaude:
        def __init__(self, **kw):
            self.messages = self.beta = self

        def create(self, **kw):
            calls.append(1)
            raise Limited()

    real = cc.anthropic.Anthropic, cc.anthropic.RateLimitError, cc.time.sleep if hasattr(cc, "time") else None
    cc.anthropic.Anthropic, cc.anthropic.RateLimitError = FakeClaude, Limited
    if hasattr(cc, "time"):
        cc.time.sleep = lambda s: None
    try:
        cc.generate_advisory(None, "", "q", [], claude_api_key="k")
    except RuntimeError as e:
        assert "Rate Limit" in str(e)
    finally:
        cc.anthropic.Anthropic, cc.anthropic.RateLimitError = real[:2]
        if real[2]:
            cc.time.sleep = real[2]
    assert len(calls) == 1, f"SDK 재시도 위에 {len(calls)}번 더 호출"


# ── O5: 이력 목록 ─────────────────────────────────────────────────────────────

def listed(page) -> list[int]:
    return [int(i) for i in re.findall(r'data-report="(\d+)"', page.text)]


def test_history_list_is_paged_and_filtered_in_the_database():
    fresh_db()
    user, v = signed_in()
    ids = [save_report(user["id"], f"보고서{i:02d}", gray=i < 3)["id"] for i in range(45)]
    assert len(listed(v.get("/reports"))) == 20
    assert sorted(listed(v.get("/reports?page=3"))) == ids[:5], "3쪽이 가장 오래된 5건이 아님"
    assert sorted(listed(v.get("/reports?gray=1"))) == ids[:3], "회색지대 필터"
    assert listed(v.get("/reports", params={"q": "보고서07"})) == [ids[7]], "키워드 필터"
    assert listed(v.get("/reports?from=2999-01-01")) == [], "기간 필터"
    assert len(listed(v.get("/reports?from=not-a-date&page=-3"))) == 20, "이상한 값에 화면이 깨짐"
    assert "법률 자문 보고서" in v.get(f"/reports/{ids[7]}").text, "상세 화면이 안 열림"


def test_similar_history_never_shows_another_users_report():
    fresh_db()
    other, _ = signed_in("mallory")
    foreign = save_report(other["id"], "남의 보고서")["id"]
    user, v = signed_in()
    mine = save_report(user["id"], "내 보고서")["id"]
    from core import models
    current = models.create_report(user["id"], None, None, "현재", "q",
                                   answer(similar_history=[foreign, mine, mine]))["id"]
    page = v.get(f"/reports/{current}").text
    assert page.count(f'href="/reports/{mine}"') == 1 and f'href="/reports/{foreign}"' not in page
    assert "남의 보고서" not in page


# ── 새 화면: 작업·템플릿·보고서 ───────────────────────────────────────────────

def test_report_is_saved_with_the_template_used_at_submit():
    fresh_db()
    from core import models
    user, v = with_key()
    used_template = template(user["id"])
    seen = {}

    def fake(**kwargs):
        seen.update(kwargs)
        models.delete_template(used_template["id"])  # 생성 중에 지워도 보고서는 남는다
        return json.loads(answer(summary="요약1"))

    with advisor(fake):
        ask(v, "CCTV 설치", env_context="8대", template_id=used_template["id"])
        state = wait_job(user["id"])
    assert seen["template"] == {"sector": "IT/소프트웨어"}, seen["template"]
    (report,) = reports_of(user["id"])
    assert state["report_id"] == report["id"] and report["template_snapshot"] == used_template["items"]
    assert report["prompt"] == "[현재 상황]\n8대\n\n[자문 요청]\nCCTV 설치"
    page = v.get(f"/reports/{report['id']}").text
    assert "IT/소프트웨어" in page and "8대" in page, "보고서에 당시 조건이 안 보임"
    again = v.get(f"/advice?from={report['id']}").text
    assert ">CCTV 설치</textarea>" in again and ">8대</textarea>" in again, "같은 조건으로 다시 요청할 수 없음"


def test_one_job_at_a_time_and_cancel_saves_nothing():
    fresh_db()
    from core import jobs
    user, v = with_key()
    gate = threading.Event()

    def slow(**kwargs):
        kwargs["on_step"]("법령 검색: CCTV")
        gate.wait(timeout=30)
        kwargs["on_step"]("답변 작성 중")
        return json.loads(answer())

    with advisor(slow):
        page = ask(v, "첫 요청")
        assert page.url.path == "/advice/job"
        for _ in range(200):
            if v.get("/advice/job/status").json()["text"] == "법령 검색: CCTV":
                break
            time.sleep(0.02)
        assert v.get("/advice/job/status").json() == {"running": True, "text": "법령 검색: CCTV"}
        first = jobs.status(user["id"])
        assert ask(v, "두 번째").url.path == "/advice/job" and jobs.status(user["id"])["save"] == first["save"]
        v.post("/advice/job/cancel")
        assert not v.get("/advice/job/status").json()["running"]
        gate.set()
        time.sleep(0.3)
    assert reports_of(user["id"]) == [], "취소한 요청이 저장됨"
    assert ">첫 요청</textarea>" in v.get("/advice").text, "취소하면 입력이 사라짐"


def test_api_error_is_explained_and_input_is_kept():
    fresh_db()
    user, v = with_key()

    def rejected(**kwargs):
        raise cc.anthropic.AuthenticationError.__new__(cc.anthropic.AuthenticationError)

    def broken(**kwargs):
        raise KeyError("secret-internal-detail")

    for fake, word in ((rejected, "키를 거부"), (broken, "서버 로그")):
        with advisor(fake):
            ask(v, "남아야 하는 질문")
            wait_job(user["id"])
        page = v.get("/advice/job")
        assert word in alerts(page)[0] and "secret-internal-detail" not in page.text, alerts(page)
        assert ">남아야 하는 질문</textarea>" in v.get("/advice").text


def test_missing_key_is_told_before_typing():
    fresh_db()
    user, v = signed_in()
    page = v.get("/advice").text
    assert 'href="/account"' in page and "disabled" in page
    assert alerts(ask(v)) and reports_of(user["id"]) == []


def test_other_users_templates_and_reports_are_404():
    fresh_db()
    from core import models
    owner, _ = signed_in("owner")
    theirs = template(owner["id"], "남의 템플릿")
    report = save_report(owner["id"], "남의 보고서")["id"]
    _, v = with_key("mallory")
    for path in (f"/reports/{report}", f"/reports/{report}/pdf", f"/templates/{theirs['id']}/edit",
                 f"/advice?from={report}"):
        assert v.get(path).status_code == 404, path
    form = {"name": "가로챔", "scope": "all"}
    for path in (f"/reports/{report}/delete", f"/templates/{theirs['id']}", f"/templates/{theirs['id']}/delete"):
        assert v.post(path, data=form).status_code == 404, path
    assert ask(v, template_id=theirs["id"]).status_code == 404
    assert models.get_template_by_id(theirs["id"])["template_name"] == "남의 템플릿"
    assert models.get_report_by_id(report)
    assert "남의" not in v.get("/advice").text + v.get("/reports").text


def test_templates_are_edited_by_id_and_names_do_not_repeat():
    fresh_db()
    from core import models
    user, v = signed_in()
    page = v.post("/templates", data={"name": "본사", "use_sector": "on", "sector": "제조", "size": "대기업"})
    (made,) = models.get_templates_by_user(user["id"])
    assert page.url.path == "/advice" and page.url.params["template"] == str(made["id"]), "만든 템플릿이 선택되지 않음"
    items = json.loads(made["items"])
    assert items["sector"] == {"value": "제조", "enabled": True} and items["size"]["enabled"] is False
    assert alerts(v.post("/templates", data={"name": "본사"})), "같은 이름이 또 만들어짐"
    assert alerts(v.post("/templates", data={"name": "  "}))
    v.post("/templates", data={"name": "지사"})
    other = next(t for t in models.get_templates_by_user(user["id"]) if t["template_name"] == "지사")
    assert alerts(v.post(f"/templates/{other['id']}", data={"name": "본사"}))
    v.post(f"/templates/{made['id']}", data={"name": "본사", "use_sector": "on", "sector": "없는 값"})
    assert json.loads(models.get_template_by_id(made["id"])["items"])["sector"]["value"] != "없는 값"
    report = models.create_report(user["id"], made["id"], made["items"], "s", "p", answer())["id"]
    v.post(f"/templates/{made['id']}/delete", data={"scope": "keep"})
    assert not models.get_template_by_id(made["id"]) and models.get_report_by_id(report)


def test_model_text_is_not_interpreted_as_markup():
    fresh_db()
    from core import models
    user, v = signed_in()
    result = answer(
        summary="<script>a()</script>",
        conclusion="## 결론\n\n**보관** 1~3년, 51~300명\n\n<script>b()</script> ![x](https://evil.test/p)",
        applicable_laws=[{"law_name": "법 <b>굵게</b>", "article": "제1조", "content": "1년~3년 … 5년~7년"}],
        precedents=["옛 형식의 문자열"], gray_areas=["~주의~"])
    rid = models.create_report(user["id"], None, "{손상", "s", "p ~~a~~", result)["id"]
    page = v.get(f"/reports/{rid}").text
    assert "<script>a" not in page and "<script>b" not in page and "<b>굵게" not in page
    assert "<img" not in page and "<del>" not in page and "<s>" not in page
    assert "51~300명" in page and "1년~3년 … 5년~7년" in page and "<strong>보관</strong>" in page
    broken = models.create_report(user["id"], None, None, "s", "p", "{손상")["id"]
    assert alerts(v.get(f"/reports/{broken}")) and v.get("/reports").status_code == 200


def test_wrongly_shaped_stored_values_do_not_break_the_screens():
    """옛 버전이 저장한 결과·템플릿은 지금 형식과 다를 수 있다."""
    fresh_db()
    from core import models
    user, v = with_key()
    old = json.dumps({"summary": 1, "conclusion": "c", "applicable_laws": "없음", "precedents": "없음",
                      "gray_areas": "없음", "similar_history": "1", "failed_searches": 5}, ensure_ascii=False)
    rid = models.create_report(user["id"], None, '{"sector": "IT"}', "s", "p", old)["id"]
    assert v.get(f"/reports/{rid}").status_code == 200
    assert v.get(f"/reports/{rid}/pdf").content.startswith(b"%PDF")
    assert v.get("/reports").status_code == 200
    nulls = answer(applicable_laws=[{"law_name": "법", "article": None, "content": None}],
                   precedents=[{"case_no": None, "summary": 3, "relevance": None}])
    rid = models.create_report(user["id"], None, None, "s", "p", nulls)["id"]
    assert "None" not in v.get(f"/reports/{rid}").text, "빈 값이 None으로 보임"
    assert v.get(f"/reports/{rid}/pdf").content.startswith(b"%PDF")
    tid = models.create_template(user["id"], "옛것", '{"sector": "IT", "size": {"enabled": true}}')["id"]
    assert v.get("/advice").status_code == 200
    assert v.get(f"/templates/{tid}/edit").status_code == 200
    with advisor(lambda **kw: json.loads(answer())):
        assert ask(v, template_id=str(tid)).status_code == 200
        wait_job(user["id"])


def test_cited_articles_show_the_stored_text():
    fresh()
    from core import models
    user, v = signed_in()
    law = models.get_all_laws()[0]
    article = chunk("15", "저장된 원문입니다", mst=law.mst_id)
    article.article_label = "제15조(시험)"
    cs.upsert_chunks([article])
    cited = [{"law_name": law.law_name.replace(" ", ""), "article": "제15조(수집) 제1항", "content": "요약"},
             {"law_name": law.law_name, "article": "제99조", "content": "요약"}]
    rid = models.create_report(user["id"], None, None, "s", "p", answer(applicable_laws=cited))["id"]
    page = v.get(f"/reports/{rid}").text
    assert "저장된 원문입니다" in page and page.count("원문 확인 안 됨") == 1


def test_pdf_is_downloaded_from_the_report():
    fresh_db()
    user, v = signed_in()
    rid = save_report(user["id"], "pdf")["id"]
    pdf = v.get(f"/reports/{rid}/pdf")
    assert pdf.content.startswith(b"%PDF") and "attachment" in pdf.headers["content-disposition"]
    v.post(f"/reports/{rid}/delete")
    assert v.get(f"/reports/{rid}").status_code == 404


def test_law_search_has_its_own_address():
    fresh()
    _, v = signed_in()
    cs.upsert_chunks([chunk("1", "수집 제한\n① 첫째 항")])
    page = v.get("/search", params={"q": "수집", "n": "999", "sector": "제조"})
    assert "① 첫째 항" in page.text and 'value="수집"' in page.text
    assert v.get("/search").status_code == 200


def test_article_keeps_its_line_breaks():
    from bs4 import BeautifulSoup
    from core.rag.chunker import parse_chunks
    xml = ("<법령><조문><조문단위 조문키='1'><조문번호>1</조문번호><조문여부>조문</조문여부>"
           "<조문내용>제1조(목적)</조문내용><항><항내용>① 첫째 &lt;개정 2020. 1. 1.&gt;</항내용>"
           "<호><호내용>1.  하나</호내용></호></항><항><항내용>② 둘째</항내용></항></조문단위></조문></법령>")
    (parsed,) = parse_chunks(BeautifulSoup(xml, "lxml-xml"), "m", "법", "법률", "20260101", "공통", None, None)
    assert parsed.full_text.split("\n")[1:] == ["① 첫째", "  1. 하나", "② 둘째"], repr(parsed.full_text)


def test_progress_names_what_is_being_searched():
    steps = []
    reply = used("rag_search")
    reply.content[0].input = {"query": "CCTV 고지"}
    advise([reply, said(answer())], on_step=steps.append)
    assert any("CCTV 고지" in text for text in steps) and len(steps) >= 2, steps


if __name__ == "__main__":
    run_tests(globals())
