"""
test/test_rag.py — 수집·검색 결함 회귀 검사 (REVIEW.md A6~A8, B2, B3, O1)

test_critical.py의 환경(임시 DB·Chroma)을 그대로 쓴다. 법령 API와 임베딩은 대역이다.
실행: python -B test/test_rag.py
"""

import os
import threading
import time
import types
from urllib.parse import parse_qs, urlsplit

from test_critical import (  # noqa: I001 — 먼저 import해야 환경이 설정된다
    fresh_db, new_visitor, otp_login, run_tests,
)
from test_security import make_user

from bs4 import BeautifulSoup

from core.rag import chroma_store as cs
from core.rag import collector
from core.rag.chunker import LawChunk, parse_chunks

_SEEN = 260  # 대역 모델이 읽는 길이. 실제 모델도 128토큰 뒤는 버린다.


def _vec(text: str) -> list[float]:
    head = text[:_SEEN]
    return [1.0 if "파기의무" in head else 0.0, 1.0 if "수집" in head else 0.0, 0.1]


cs.embed_texts = lambda texts, batch_size=32: [_vec(t) for t in texts]
cs.embed_query = _vec


def fresh() -> None:
    fresh_db()
    client = cs._get_client()
    if any(c.name == cs.COLLECTION_NAME for c in client.list_collections()):
        client.delete_collection(cs.COLLECTION_NAME)


def chunk(cid: str, body: str, mst: str = "m1", category: str = "공통", sector: str = "") -> LawChunk:
    label = f"제{cid}조(시험)"
    return LawChunk(f"{mst}_{cid}", "시험법", mst, "법률", cid, "시험", label,
                    f"시험법 {label} {body}", "20260101", category, sector, "")


LONG = "① 개인정보를 수집할 때에는 " + "목적을 알려야 한다. " * 60 + "② 파기의무를 진다."


def articles() -> int:
    return cs.get_collection_count()


def fake_law_api(date: str = "20260101", fail: bool = False, gate: threading.Event | None = None) -> list[str]:
    """법령 API 대역. MST=X → 법령ID X, 본문은 조문 1개. 요청 URL 목록을 반환."""
    urls = []

    def get(url, timeout):
        urls.append(url)
        if gate:
            gate.wait(timeout=30)
        if fail:
            raise collector.requests.ConnectionError(f"법령 API 접속 실패: {url}")
        query = parse_qs(urlsplit(url).query)
        law_id = query.get("MST", query.get("ID"))[0]
        body = (f"<법령><기본정보><법령ID>{law_id}</법령ID><시행일자>{date}</시행일자></기본정보>"
                "<조문><조문단위 조문키='0001001'><조문번호>1</조문번호><조문여부>조문</조문여부>"
                f"<조문내용>제1조 법령 {law_id}의 본문</조문내용></조문단위></조문></법령>")
        return types.SimpleNamespace(content=body.encode(), raise_for_status=lambda: None)

    collector.requests.get = get
    collector.REQUEST_INTERVAL = 0
    collector.MAX_RETRY = 1
    return urls


def only_law(mst: str = "111", **columns) -> int:
    """레지스트리에 법령 하나만 남긴다."""
    from core import models
    from core.db import get_conn
    with get_conn() as conn:
        conn.execute("DELETE FROM law_registry")
    return models.add_law("시험법", mst, "법률", columns.get("category", "공통")).id


def admin_page():
    _, secret = make_user("boss", "admin")
    at = new_visitor()
    otp_login(at, "boss", secret)
    at.session_state["page"] = "admin"
    at.run()
    return at


def wait_for_sync() -> dict:
    from core.rag import sync
    for _ in range(300):
        if not sync.job_status()["running"]:
            return sync.job_status()
        time.sleep(0.1)
    raise AssertionError("수집 작업이 끝나지 않음")


# ── B2: 가지조문 ──────────────────────────────────────────────────────────────

def test_branch_article_number_is_kept():
    xml = ("<법령><조문><조문단위 조문키='0007021'><조문번호>7</조문번호><조문가지번호>2</조문가지번호>"
           "<조문여부>조문</조문여부><조문제목>구성</조문제목><조문내용>본문</조문내용></조문단위></조문></법령>")
    (parsed,) = parse_chunks(BeautifulSoup(xml, "lxml-xml"), "m", "법", "법률", "20260101", "공통", None, None)
    assert parsed.article_label == "제7조의2(구성)", parsed.article_label


# ── B3: 필터 없는 검색 ────────────────────────────────────────────────────────

def test_search_without_filter_covers_every_category():
    fresh()
    cs.upsert_chunks([chunk("1", "일반 조문"),
                      chunk("2", "파기의무", category="업종별", sector="금융/핀테크"),
                      chunk("3", "파기의무", category="업종별", sector="의료/헬스케어")])
    assert {r["article_no"] for r in cs.search("파기의무")} == {"1", "2", "3"}
    filtered = {r["article_no"] for r in cs.search("파기의무", sector="금융/핀테크")}
    assert filtered == {"1", "2"}, f"업종 필터: {filtered}"


# ── O1: 긴 조문 ───────────────────────────────────────────────────────────────

def test_the_end_of_a_long_article_is_searchable():
    fresh()
    cs.sync_law_chunks("m1", [chunk("1", LONG), chunk("2", "수집 제한")])
    results = cs.search("파기의무", n_results=5)
    assert results[0]["article_no"] == "1" and results[0]["distance"] < 0.01, \
        f"뒷부분이 검색되지 않음: {[(r['article_no'], round(r['distance'], 3)) for r in results]}"
    assert results[0]["full_text"].endswith("파기의무를 진다."), "조문 전체가 아닌 조각이 반환됨"
    assert sorted(r["article_no"] for r in results) == ["1", "2"], "같은 조문이 중복 반환됨"
    assert articles() == 2, f"조문 수가 아닌 벡터 수를 셈: {articles()}"


def test_resync_leaves_no_stale_pieces():
    fresh()
    cs.sync_law_chunks("m1", [chunk("1", LONG)])
    result = cs.sync_law_chunks("m1", [chunk("1", "짧게 개정")])
    assert result == {"inserted": 0, "updated": 1, "deleted": 0, "unchanged": 0}, result
    assert cs._get_collection().count() == 1, "옛 조각이 남음"
    assert cs.sync_law_chunks("m1", [chunk("1", "짧게 개정")])["unchanged"] == 1


def test_changed_classification_reaches_the_index():
    fresh()
    cs.sync_law_chunks("m1", [chunk("1", "본문")])
    moved = chunk("1", "본문", category="업종별", sector="제조")
    assert cs.sync_law_chunks("m1", [moved])["updated"] == 1, "분류만 바뀐 조문이 갱신되지 않음"
    assert not cs.search("본문", sector="금융/핀테크")


# ── A6: 옛 조문 ───────────────────────────────────────────────────────────────

def _edit_law(at, law_id: int, mst: str | None = None, active: bool | None = None):
    at.button(key=f"edit_{law_id}").click().run()
    if mst is not None:
        next(t for t in at.text_input if t.label == "MST ID").input(mst)
    if active is not None:
        next(c for c in at.checkbox if c.label == "활성화").set_value(active)
    next(b for b in at.button if b.label == "저장").click().run()


def test_changing_the_mst_removes_the_old_articles():
    fresh()
    law_id = only_law("111")
    cs.upsert_chunks([chunk("1", "옛 조문", mst="111")])
    _edit_law(admin_page(), law_id, mst="222")
    assert articles() == 0, "바꾸기 전 MST의 조문이 남음"


def test_deactivating_a_law_removes_its_articles():
    fresh()
    law_id = only_law("111")
    cs.upsert_chunks([chunk("1", "옛 조문", mst="111")])
    _edit_law(admin_page(), law_id, active=False)
    assert articles() == 0, "비활성 법령의 조문이 계속 검색됨"


def test_a_law_without_articles_is_collected_even_if_the_date_is_unchanged():
    fresh()
    only_law("111")
    fake_law_api()
    from core.rag import sync
    sync.sync_all()
    cs.delete_by_mst_id("111")  # 비활성화했다가 되살린 경우 등
    sync.sync_all()
    assert articles() == 1, "시행일이 같다는 이유로 빈 법령을 건너뜀"


# ── A7: 초기화 후 재수집 ──────────────────────────────────────────────────────

def _run_reset(at) -> dict:
    at.button(key="btn_rag_reset").click().run()
    at.button(key="rag_yes").click().run()
    return wait_for_sync()


def test_failed_rebuild_keeps_the_existing_articles():
    fresh()
    only_law("111")
    cs.upsert_chunks([chunk("1", "기존 조문", mst="111")])
    at = admin_page()
    fake_law_api(fail=True)
    status = _run_reset(at)
    assert articles() == 1, "수집에 실패했는데 기존 조문이 삭제됨"
    assert status["result"]["failed"], status
    assert "test-oc" not in str(status), "오류 문구에 법령 키가 노출됨"


def test_rebuild_drops_laws_that_are_no_longer_registered():
    fresh()
    only_law("111")
    cs.upsert_chunks([chunk("9", "지워진 법령", mst="999")])
    at = admin_page()
    fake_law_api()
    _run_reset(at)
    assert [r["mst_id"] for r in cs.search("본문")] == ["111"]


def test_collection_does_not_block_the_page():
    fresh()
    only_law("111")
    at = admin_page()
    gate = threading.Event()
    fake_law_api(gate=gate)
    from core.rag import sync
    try:
        at.button(key="btn_rag_force").click().run()
        at.button(key="rag_yes").click().run(timeout=10)
        assert sync.job_status()["running"], "화면 실행 안에서 수집함"
        assert not sync.start_job(), "수집이 겹쳐 실행됨"
    finally:
        gate.set()
    wait_for_sync()
    assert articles() == 1


# ── A8: 관리자의 법령 키 ──────────────────────────────────────────────────────

def test_admin_sync_uses_the_admins_law_key():
    fresh()
    only_law("111")
    at = admin_page()
    from core import models
    models.update_user_api_keys(models.get_user_by_username("boss")["id"], law_api_key="admin-oc")
    urls = fake_law_api()
    saved = os.environ.pop("LAW_OC_ID")
    try:
        at.button(key="btn_rag_single").click().run()
        wait_for_sync()
    finally:
        os.environ["LAW_OC_ID"] = saved
    assert urls and "OC=admin-oc&" in urls[0], f"마이페이지 키를 쓰지 않음: {urls[:1]}"


if __name__ == "__main__":
    run_tests(globals())
