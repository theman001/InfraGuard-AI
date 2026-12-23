"""
test/test_app.py — 자문 흐름·화면 기능 결함 회귀 검사 (REVIEW.md A4, A5, B1, B4~B6, O2, O5)

test_critical.py의 환경(임시 DB·Chroma, 임베딩 대역)을 그대로 쓴다. Claude API는 대역이다.
실행: python -B test/test_app.py
"""

import json
import sys
import threading
import time
import types

from test_critical import (  # noqa: I001 — 먼저 import해야 환경이 설정된다
    fresh_db, new_visitor, otp_login, run_tests, tool_executor,
)
from test_rag import admin_page, chunk, cs, fresh, only_law
from test_security import make_user

import pyotp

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


def logged_in(page: str):
    user, secret = make_user("alice")
    at = new_visitor()
    otp_login(at, "alice", secret)
    at.session_state["page"] = page
    at.run()
    return user, at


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


# ── A4: 검색 실패 알림 ────────────────────────────────────────────────────────

def test_failed_searches_are_shown_to_the_user():
    result, *_ = advise([used("search_decisions"), said(answer())], tool=lambda *a, **k: "[ERROR] down")
    assert result.get("failed_searches") == ["판례"], result.get("failed_searches")
    fresh_db()
    _, at = logged_in("dashboard")
    at.session_state["advisor_result"] = result
    at.run()
    assert any("판례 검색에 실패" in w.value for w in at.warning), [w.value for w in at.warning]


# ── B1: 과거 이력 ─────────────────────────────────────────────────────────────

def test_history_context_keeps_the_newest_entries():
    newest_first = [{"id": i, "summary": f"s{i}"} for i in range(150, 0, -1)]
    _, requests, _ = advise([said(answer())], history_list=newest_first)
    prompt = requests[0]["messages"][0]["content"]
    assert "id=150:" in prompt and "id=1:" not in prompt, "오래된 이력이 전달됨"


def test_dashboard_sends_the_newest_reports():
    fresh_db()
    from app.pages import dashboard
    from core import models
    user, at = logged_in("dashboard")
    ids = [save_report(user["id"], f"r{i}")["id"] for i in range(105)]
    models.update_user_api_keys(user["id"], llm_api_key="sk-test")
    seen = {}

    def fake(**kwargs):
        seen.update(kwargs)
        return json.loads(answer())

    real, dashboard.generate_advisory = dashboard.generate_advisory, fake
    try:
        at.text_area(key="user_query_input").input("질문")
        next(b for b in at.button if "자문 요청 시작" in b.label).click().run()
    finally:
        dashboard.generate_advisory = real
    sent = [h["id"] for h in seen["history_list"]]
    assert sent[0] == ids[-1] and ids[0] not in sent, f"최신 {sent[:2]}…"


# ── B4: PDF ───────────────────────────────────────────────────────────────────

def test_pdf_is_created_from_unbalanced_markdown():
    from app.components.pdf_export import generate_report_pdf
    text = "**굵게 *겹침** 어긋남*"
    result = json.loads(answer(conclusion=text, gray_areas=[text], failed_searches=["판례"],
                               applicable_laws=[{"law_name": text, "article": "", "content": text}],
                               precedents=[{"case_no": text, "summary": text, "relevance": text}]))
    pdf = generate_report_pdf({"created_at": "2026-01-01", "prompt": text}, result)
    assert pdf.startswith(b"%PDF")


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


def test_page_is_redrawn_once_when_a_watched_sync_finishes():
    """조각만 다시 그리면 타이머가 계속 돌고 조문 수가 옛 값으로 남는다."""
    from app.pages import admin
    redraws = []
    job = {"running": True, "label": "증분 수집", "log": [], "result": None, "error": None}

    class Box:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    quiet = lambda *a, **k: None  # noqa: E731
    fake = ns(session_state={}, rerun=lambda: redraws.append(1), info=quiet, success=quiet,
              error=quiet, text=quiet, expander=lambda *a, **k: Box())
    real = admin.st, admin.sync.job_status
    admin.st, admin.sync.job_status = fake, lambda: dict(job)
    try:
        admin._sync_status()
        assert not redraws, "진행 중인데 전체를 다시 그림"
        job.update(running=False, result={"updated": [], "skipped": [], "failed": []})
        admin._sync_status()
        admin._sync_status()
    finally:
        admin.st, admin.sync.job_status = real
    assert len(redraws) == 1, f"완료 후 전체 다시 그리기 {len(redraws)}번"


def test_admin_can_reclassify_a_law():
    fresh()
    law_id = only_law("111")
    cs.upsert_chunks([chunk("1", "본문", mst="111")])
    at = admin_page()
    at.button(key=f"edit_{law_id}").click().run()
    at.selectbox(key=f"edit_category_{law_id}").select("업종별")
    at.text_input(key=f"edit_target_{law_id}").input("제조")
    next(b for b in at.button if b.label == "저장").click().run()
    from core import models
    law = models.get_law_by_id(law_id)
    assert (law.category, law.sector) == ("업종별", "제조"), (law.category, law.sector)
    assert cs.search("본문", sector="제조") and not cs.search("본문", sector="금융/핀테크"), \
        "검색 색인의 분류가 그대로"


def test_duplicate_mst_in_law_edit_is_reported():
    fresh()
    law_id = only_law("111")
    from core import models
    models.add_law("다른법", "222", "법률", "공통")
    at = admin_page()
    at.button(key=f"edit_{law_id}").click().run()
    next(t for t in at.text_input if t.label == "MST ID").input("222")
    next(b for b in at.button if b.label == "저장").click().run()
    assert not at.exception and any("이미 등록된" in e.value for e in at.error), [e.value for e in at.error]


def test_account_and_law_rows_with_the_same_id_do_not_clash():
    """계정 ID와 법령 ID는 둘 다 1부터라 겹친다. 화면이 깨지거나 남의 삭제 확인창이 열리면 안 된다."""
    fresh()
    from core import models
    alice, _ = make_user("alice")
    assert models.get_law_by_id(alice["id"]), "전제: 계정과 같은 번호의 법령이 있어야 함"
    at = admin_page()
    assert not at.exception, [e.value[:80] for e in at.exception]
    at.button(key=f"law_del_{alice['id']}").click().run()
    at.run()  # 계정 목록이 먼저 그려지므로 겹친 상태는 다음 갱신에서 드러난다
    assert any("ChromaDB" in w.value for w in at.warning), "법령 삭제 확인창이 안 열림"
    assert not any("계정 및 연결된" in e.value for e in at.error), "계정 삭제 확인창이 함께 열림"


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

def view_buttons(at) -> list[str]:
    return [b.key for b in at.button if b.key and b.key.startswith("view_")]


def test_history_list_is_paged_and_filtered_in_the_database():
    fresh_db()
    user, at = logged_in("history")
    ids = [save_report(user["id"], f"보고서{i:02d}", gray=i < 3)["id"] for i in range(45)]
    at.run()
    assert len(view_buttons(at)) == 20, f"한 화면에 {len(view_buttons(at))}건"
    at.number_input(key="hist_page").set_value(3).run()
    assert sorted(view_buttons(at)) == sorted(f"view_{i}" for i in ids[:5]), "3쪽이 가장 오래된 5건이 아님"
    at.checkbox(key="hist_gray").check().run()
    assert sorted(view_buttons(at)) == sorted(f"view_{i}" for i in ids[:3]), "회색지대 필터"
    at.checkbox(key="hist_gray").uncheck().run()
    at.text_input(key="hist_kw").input("보고서07").run()
    assert view_buttons(at) == [f"view_{ids[7]}"], "키워드 필터"
    at.button(key=f"view_{ids[7]}").click().run()
    assert any("법률 자문 보고서" in m.value for m in at.markdown), "상세 화면이 안 열림"


def test_similar_history_never_shows_another_users_report():
    fresh_db()
    other, _ = make_user("mallory")
    foreign = save_report(other["id"], "남의 보고서")["id"]
    user, at = logged_in("dashboard")
    mine = save_report(user["id"], "내 보고서")["id"]
    at.session_state["advisor_result"] = json.loads(answer(similar_history=[foreign, mine, mine]))  # 모델이 중복해 줄 수 있다
    at.run()
    assert not at.exception, [e.value[:80] for e in at.exception]
    keys = {b.key for b in at.button if b.key}
    assert f"sim_{mine}" in keys and f"sim_{foreign}" not in keys
    at.button(key=f"sim_{mine}").click().run()
    assert at.session_state["view_report_id"] == mine and at.session_state["page"] == "history"


if __name__ == "__main__":
    run_tests(globals())
