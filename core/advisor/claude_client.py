"""
core/advisor/claude_client.py — Claude API tool_use 루프 + 응답 JSON 파싱

흐름:
  1. build_user_prompt()로 User Prompt 구성
  2. Claude API 호출 (tool_use 루프)
     - stop_reason == "tool_use": execute_tool() 실행 후 결과 추가
     - stop_reason == "end_turn": 루프 종료
  3. 최종 텍스트 블록에서 JSON 파싱
  4. 파싱·형식 오류 시 1회 재시도 (도구 사용 안 함)

공개 API:
  generate_advisory(template, env_context, user_query, history_list, history_mode)
    → dict  {summary, applicable_laws, precedents, conclusion, gray_areas, similar_history, failed_searches}
"""

import json
import logging
import os
import re
from collections.abc import Callable

import anthropic

from core.advisor.tool_definitions import ALL_TOOL_DEFINITIONS
from core.advisor.tool_executor import execute_tool
from core.advisor.prompt_builder import load_prompt, build_user_prompt
from core.advisor import debug_logger

logger = logging.getLogger(__name__)

MODEL = "claude-sonnet-5-6"
EFFORT = "medium"    # low·medium·high·xhigh·max. 답이 얕으면 올린다 (토큰·시간 증가)
MAX_TOKENS = 16000   # thinking도 이 한도를 함께 쓴다
# 안전 분류기가 거절하면 API가 같은 호출 안에서 대체 모델로 다시 처리한다
_FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_ITERATIONS = 14  # 넘으면 자문 전체가 실패한다. 고시 조회까지 하면 10번으로는 모자랄 수 있다

# 토큰·재시도 한도
_HISTORY_LIMIT = 20        # 히스토리 최대 전달 건수 (토큰 절감)
_HISTORY_SUMMARY_MAX = 80  # 히스토리 요약 최대 글자 수
_MAX_RETRIES = 4           # 429·5xx 재시도 (SDK가 retry-after를 지키며 수행)

# 필수 키 — 파싱 결과 검증용
_REQUIRED_KEYS = {"summary", "applicable_laws", "precedents", "conclusion",
                  "gray_areas", "similar_history"}
_LIST_ITEMS = {"applicable_laws": dict, "precedents": dict, "gray_areas": str, "similar_history": int}

_SEARCH_KIND = {"rag_search": "법령", "search_decisions": "판례", "get_decision_text": "판례",
                "search_admin_rule": "고시", "get_admin_rule": "고시"}
_STEP = {"rag_search": "법령 검색", "search_decisions": "판례 검색", "get_decision_text": "판례 원문 확인",
         "search_admin_rule": "고시 검색", "get_admin_rule": "고시 원문 확인"}
# 도구 결과 길이 한도(글자). 고시는 한 건이 1만 자를 넘고 필요한 조문이 뒤에 있다
# ponytail: 이보다 긴 고시는 잘린다. 그때는 Claude가 jo·keyword로 조문만 다시 조회한다
_RESULT_LIMIT = 6000
_RESULT_LIMITS = {"get_admin_rule": 20000}


def generate_advisory(
    template: dict | None,
    env_context: str,
    user_query: str,
    history_list: list[dict],
    history_mode: str = "OFF",
    claude_api_key: str = "",
    law_api_key: str = "",
    on_step: Callable[[str], None] | None = None,
) -> dict:
    """
    자문 생성 메인 함수.

    Args:
        template:       회사 컨텍스트 템플릿 (없으면 None)
        env_context:    현재 상황 서술
        user_query:     자문 요청 본문
        history_list:   [{id, summary}, ...] 최신순
        history_mode:   "ON" | "OFF"
        claude_api_key: 사용자 LLM API 키 (우선). 없으면 .env CLAUDE_API_KEY 폴백.
        law_api_key:    사용자 국가법령 API 키 (MCP 호출용). 없으면 .env LAW_OC_ID 폴백.
        on_step:        진행 문구를 받는 함수. 여기서 예외를 던지면 다음 호출 전에 중단된다.

    Returns:
        자문 결과 dict
        {summary, applicable_laws, precedents, conclusion, gray_areas, similar_history,
         failed_searches: 실패한 검색 종류 ("법령"·"판례"·"고시")}

    Raises:
        RuntimeError: Claude API 호출 실패 또는 JSON 파싱 최종 실패
    """
    # API 키 우선순위: 인자 > .env
    api_key = (
        claude_api_key.strip()
        or os.environ.get("CLAUDE_API_KEY", "")
    )
    if not api_key or api_key == "your_claude_api_key_here":
        raise RuntimeError(
            "Claude API 키가 설정되지 않았습니다. "
            "'내 계정'에서 Claude API 키를 등록하거나 .env의 CLAUDE_API_KEY를 확인하세요."
        )

    client = anthropic.Anthropic(api_key=api_key, max_retries=_MAX_RETRIES)

    # 히스토리 토큰 절감: 최근 N건 + 요약 길이 제한
    trimmed_history = [
        {"id": h["id"], "summary": (h["summary"] or "")[:_HISTORY_SUMMARY_MAX]}
        for h in history_list[:_HISTORY_LIMIT]
    ]

    user_prompt = build_user_prompt(
        template=template,
        env_context=env_context,
        user_query=user_query,
        history_list=trimmed_history,
        history_mode=history_mode,
    )

    messages: list[dict] = [{"role": "user", "content": user_prompt}]

    # law_api_key 우선순위: 인자 > .env
    _law_key = law_api_key.strip() or os.environ.get("LAW_OC_ID", "")

    # ── 디버그 세션 초기화 ────────────────────────────────────────────────────
    dbg = debug_logger.new_session(
        user_query=user_query,
        history_mode=history_mode,
        template_used=template is not None,
    )

    failed_searches: set[str] = set()
    step = on_step or (lambda text: None)

    def finish(response) -> dict:
        result = _parse_advisory_json(_extract_text(response.content), client, messages, response)
        result["failed_searches"] = sorted(failed_searches)
        return result

    # ── tool_use 루프 ─────────────────────────────────────────────────────────
    try:
        for iteration in range(MAX_ITERATIONS):
            logger.debug("Claude API 호출 (iteration=%d)", iteration + 1)

            step("답변 작성 중" if iteration else "요청 분석 중")
            response = _create(client, messages)

            logger.debug("stop_reason=%s", response.stop_reason)

            if response.stop_reason == "end_turn":
                debug_logger.record_iteration(dbg, iteration + 1, response, [])
                debug_logger.finalize_session(dbg)
                return finish(response)

            if response.stop_reason == "tool_use":
                messages.append({"role": "assistant", "content": response.content})

                tool_results = []
                tools_called = []
                for block in response.content:
                    if block.type == "tool_use":
                        logger.debug("tool 실행: %s  input=%s", block.name, block.input)
                        query = str((block.input or {}).get("query", ""))[:60]
                        step(f"{_STEP.get(block.name, block.name)}{': ' + query if query else ''}")
                        result_text = execute_tool(block.name, block.input, law_api_key=_law_key)
                        # tool 결과도 길이 제한 (판례 원문 등이 너무 길면 토큰 급증)
                        limit = _RESULT_LIMITS.get(block.name, _RESULT_LIMIT)
                        # 컨테이너 로그로 원인을 찾는다. 검색어(query)는 질문 내용이라 남기지 않는다
                        asked = {k: v for k, v in (block.input or {}).items() if k != "query"}
                        if len(result_text) > limit:
                            logger.warning("도구 결과 잘림: %s %s %d자 중 %d자만 전달",
                                           block.name, asked, len(result_text), limit)
                            result_text = result_text[:limit] + "\n...(이하 생략)"
                        logger.debug("tool 결과 길이: %d chars", len(result_text))
                        if result_text.startswith("[ERROR]"):
                            shown = result_text.replace(_law_key, "***") if _law_key else result_text
                            logger.warning("도구 실패: %s %s %s", block.name, asked, " ".join(shown[:200].split()))
                            failed_searches.add(_SEARCH_KIND.get(block.name, block.name))
                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": block.id,
                            "content": result_text,
                            "is_error": result_text.startswith("[ERROR]"),
                        })
                        tools_called.append({
                            "name": block.name,
                            "input": block.input,
                            "result_chars": len(result_text),
                            "result_preview": result_text[:200],
                        })

                debug_logger.record_iteration(dbg, iteration + 1, response, tools_called)
                messages.append({"role": "user", "content": tool_results})
                continue

            # 예상치 못한 stop_reason
            logger.warning("예상치 못한 stop_reason: %s", response.stop_reason)
            debug_logger.record_iteration(dbg, iteration + 1, response, [])
            debug_logger.finalize_session(dbg)
            return finish(response)

        err_msg = f"tool_use 루프가 MAX_ITERATIONS({MAX_ITERATIONS})를 초과했습니다."
        debug_logger.finalize_session(dbg, status="error", error=err_msg)
        raise RuntimeError(err_msg)

    except RuntimeError:
        raise
    except Exception as e:
        debug_logger.finalize_session(dbg, status="error", error=str(e))
        raise


def _create(client: anthropic.Anthropic, messages: list[dict], **extra):
    """
    Claude API 호출. 시스템 프롬프트·도구 정의·쌓인 대화를 프롬프트 캐시에 올린다.
    재시도는 SDK(max_retries)가 한다.
    """
    try:
        response = client.beta.messages.create(
            model=MODEL,
            system=[{
                "type": "text",
                "text": load_prompt("system_prompt.md"),
                "cache_control": {"type": "ephemeral"},
            }],  # type: ignore[arg-type]
            messages=messages,
            tools=ALL_TOOL_DEFINITIONS,  # type: ignore[arg-type]
            max_tokens=MAX_TOKENS,
            output_config={"effort": EFFORT},
            cache_control={"type": "ephemeral"},  # 도구 결과가 쌓인 대화까지 캐시
            betas=[_FALLBACK_BETA],
            fallbacks="default",
            **extra,
        )
    except anthropic.RateLimitError as e:
        raise RuntimeError(
            f"API 요청 한도(Rate Limit) 초과로 자문 생성에 실패했습니다. 잠시 후 다시 시도해주세요. ({e})"
        ) from e
    if response.stop_reason == "refusal":
        raise RuntimeError("Claude가 안전 정책에 따라 이 요청의 답변을 거절했습니다. 요청 내용을 바꿔 다시 시도해주세요.")
    if response.stop_reason == "max_tokens":
        raise RuntimeError("답변이 길이 한도를 넘어 잘렸습니다. 요청 범위를 좁혀 다시 시도해주세요.")
    return response


# ─────────────────────────────────────────────────────────────────────────────
# 내부 헬퍼
# ─────────────────────────────────────────────────────────────────────────────

def _extract_text(content: list) -> str:
    """응답 content 블록에서 텍스트만 추출."""
    parts = []
    for block in content:
        if hasattr(block, "type") and block.type == "text":
            parts.append(block.text)
    return "\n".join(parts).strip()


def _parse_advisory_json(
    text: str,
    client: anthropic.Anthropic,
    messages: list[dict],
    last_response,
) -> dict:
    """
    JSON 파싱·형식 확인. 실패 시 1회 재시도.
    """
    result = _checked(_try_parse_json(text))
    if result is not None:
        return result

    # ── 재시도: Claude에게 JSON만 다시 요청 ──────────────────────────────────
    logger.warning("JSON 파싱 실패. 재시도합니다. raw text=%s", text[:200])

    retry_messages = list(messages)
    # 받은 응답은 고치지 않고 돌려준다 (thinking 블록을 빼면 400).
    # tool_use가 있으면 결과 없이 보낼 수 없어 통째로 뺀다.
    said = last_response.content
    if said and not any(getattr(b, "type", "") == "tool_use" for b in said):
        retry_messages.append({"role": "assistant", "content": said})
    retry_messages.append({
        "role": "user",
        "content": (
            "응답을 JSON 형식으로 다시 출력하세요. "
            "JSON 외 텍스트(설명, 마크다운 코드블록 등)는 포함하지 마세요. "
            "필수 키: summary(문자열), applicable_laws(객체 배열), precedents(객체 배열), "
            "conclusion(문자열), gray_areas(문자열 배열), similar_history(정수 배열)"
        ),
    })

    retry_response = _create(client, retry_messages, tool_choice={"type": "none"})
    retry_text = _extract_text(retry_response.content)
    result = _checked(_try_parse_json(retry_text))
    if result is not None:
        return result

    raise RuntimeError(
        f"답변 형식이 맞지 않아 결과를 만들지 못했습니다. 다시 시도해주세요.\n--- raw ---\n{retry_text[:500]}"
    )


def _checked(result) -> dict | None:
    """필수 키와 값의 형식 확인. null은 빈 값으로 바꾼다. 틀리면 None."""
    if not isinstance(result, dict) or not _REQUIRED_KEYS <= result.keys():
        return None
    for key in ("summary", "conclusion"):
        result[key] = result[key] or ""
        if not isinstance(result[key], str):
            return None
    for key, kind in _LIST_ITEMS.items():
        result[key] = result[key] or []
        if not isinstance(result[key], list) or not all(isinstance(x, kind) for x in result[key]):
            return None
    return _without_images(result)


def _without_images(value):
    """
    답변의 마크다운 이미지를 링크로 바꾼다. 이미지는 화면에 뜨는 순간 외부로 요청이 나가므로,
    법령·판례 본문에 섞인 지시가 질문 내용을 빼내는 통로가 될 수 있다.
    """
    if isinstance(value, str):
        return re.sub(r"\\*!\[", "[", value)
    if isinstance(value, list):
        return [_without_images(v) for v in value]
    if isinstance(value, dict):
        return {k: _without_images(v) for k, v in value.items()}
    return value


def _try_parse_json(text: str) -> dict | None:
    """
    텍스트에서 JSON 파싱 시도.
    마크다운 코드블록 제거 후 시도. 실패하면 None 반환.
    """
    if not text:
        return None

    # 마크다운 코드블록 제거
    cleaned = re.sub(r"```(?:json)?\s*", "", text).replace("```", "").strip()

    # JSON 오브젝트 영역만 추출 (앞뒤 불필요 텍스트 제거)
    match = re.search(r"\{[\s\S]*\}", cleaned)
    if match:
        cleaned = match.group(0)

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        return None
