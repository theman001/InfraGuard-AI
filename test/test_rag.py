"""
test/test_rag.py — 수집·검색 결함 회귀 검사 (REVIEW.md A6~A8, B2, B3, O1)

test_critical.py의 환경(임시 DB·Chroma)을 그대로 쓴다. 법령 API와 임베딩은 대역이다.
실행: python -B test/test_rag.py
"""

import json
import os
import tempfile
import threading
import time
import types
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from test_critical import (  # noqa: I001 — 먼저 import해야 환경이 설정된다
    alerts, fresh_db, new_visitor, otp_login, run_tests,
)
from test_security import make_user, signed_in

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


def fake_law_api(date: str = "20260101", fail: bool = False, gate: threading.Event | None = None,
                 numbers: tuple[str, ...] = ("1",)) -> list[str]:
    """법령 API 대역. MST=X → 법령ID X, 본문은 numbers 번호의 조문. 요청 URL 목록을 반환."""
    urls = []

    def get(url, timeout):
        urls.append(url)
        if gate:
            gate.wait(timeout=30)
        if fail:
            raise collector.requests.ConnectionError(f"법령 API 접속 실패: {url}")
        query = parse_qs(urlsplit(url).query)
        law_id = query.get("MST", query.get("ID"))[0]
        units = "".join(
            f"<조문단위 조문키='000{n}001'><조문번호>{n}</조문번호><조문여부>조문</조문여부>"
            f"<조문내용>제{n}조 법령 {law_id}의 본문</조문내용></조문단위>" for n in numbers)
        body = (f"<법령><기본정보><법령ID>{law_id}</법령ID><시행일자>{date}</시행일자></기본정보>"
                f"<조문>{units}</조문></법령>")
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
    """관리자로 로그인한 방문자."""
    return signed_in("boss", "admin")[1]


def law_form(law_id: int, **changes) -> dict:
    """법령 수정 화면이 보내는 값 (바꾸지 않은 칸은 현재 값)."""
    from core import models
    law = models.get_law_by_id(law_id)
    data = {"law_name": law.law_name, "mst_id": law.mst_id, "law_type": law.law_type or "법률",
            "category": law.category or "공통", "target": law.sector or law.cert or "", "active": "on"}
    data.update(changes)
    return {key: value for key, value in data.items() if value is not None}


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

def _edit_law(v, law_id: int, mst: str | None = None, active: bool | None = None):
    changes = {}
    if mst is not None:
        changes["mst_id"] = mst
    if active is False:
        changes["active"] = None
    return v.post(f"/admin/laws/{law_id}", data=law_form(law_id, **changes))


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

def _run_reset(v) -> dict:
    v.post("/admin/rag/sync", data={"mode": "rebuild"})
    return wait_for_sync()


@contextmanager
def defaults(*laws: tuple[str, dict]):
    """기본값 법령 목록을 시험용 (MST, 추가 항목) 목록으로 바꾼다."""
    from core import db
    rows = [{"law_name": "시험법", "mst_id": mst, "law_type": "법률", "category": "공통",
             "sector": None, "cert": None, **extra} for mst, extra in laws]
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "laws.json"
        path.write_text(json.dumps(rows), encoding="utf-8")
        saved, db.SEED_PATH = db.SEED_PATH, path
        try:
            yield
        finally:
            db.SEED_PATH = saved


def registry() -> list[str]:
    from core import models
    return sorted(law.mst_id for law in models.get_all_laws())


def test_rebuild_resets_the_law_list_to_the_defaults():
    fresh()
    only_law("999")  # 관리 화면에서 넣은 법령
    cs.upsert_chunks([chunk("9", "예전 법령", mst="999")])
    with defaults(("111", {}), ("222", {"articles": ["2"]})):
        v = admin_page()
        fake_law_api(numbers=("1", "2"))
        status = _run_reset(v)
    assert registry() == ["111", "222"], f"법령 목록이 기본값으로 바뀌지 않음: {registry()}"
    got = sorted((r["mst_id"], r["article_no"]) for r in cs.search("본문", n_results=20))
    assert got == [("111", "1"), ("111", "2"), ("222", "2")], got
    assert not status["result"]["failed"], status


def test_incremental_collection_keeps_the_admins_law_list():
    fresh()
    only_law("999")
    fake_law_api()
    from core.rag import sync
    with defaults(("111", {})):
        sync.sync_all()
    assert registry() == ["999"], "증분 수집이 법령 목록을 바꿈"


def test_failed_rebuild_keeps_the_existing_articles():
    fresh()
    only_law("111")
    cs.upsert_chunks([chunk("1", "기존 조문", mst="111")])
    with defaults(("111", {})):
        v = admin_page()
        fake_law_api(fail=True)
        status = _run_reset(v)
    assert articles() == 1, "수집에 실패했는데 기존 조문이 삭제됨"
    assert status["result"]["failed"], status
    assert "test-oc" not in str(status), "오류 문구에 법령 키가 노출됨"


def test_a_law_whose_listed_articles_are_missing_keeps_the_old_ones():
    fresh()
    only_law("111")
    cs.upsert_chunks([chunk("1", "기존 조문", mst="111")])
    with defaults(("111", {"articles": ["7"]})):
        v = admin_page()
        fake_law_api()
        status = _run_reset(v)
    assert articles() == 1, "남길 조문 번호가 안 맞아 법령이 비워짐"
    assert status["result"]["failed"], status


def test_database_from_the_previous_version_gains_the_article_column():
    fresh()
    from core import db, models
    with db.get_conn() as conn:
        conn.execute("DROP TABLE law_registry")
        conn.execute("""CREATE TABLE law_registry (
            id INTEGER PRIMARY KEY AUTOINCREMENT, law_name TEXT NOT NULL, mst_id TEXT NOT NULL UNIQUE,
            law_type TEXT, category TEXT, sector TEXT, cert TEXT, is_active INTEGER NOT NULL DEFAULT 1,
            last_effective_date TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))""")
        conn.execute("INSERT INTO law_registry (law_name, mst_id) VALUES ('옛 법', '111')")
    db.init_schema()
    assert [(law.mst_id, law.articles) for law in models.get_all_laws()] == [("111", None)]


def test_default_list_keeps_decrees_searchable_for_every_sector():
    from core import db
    laws = json.loads(db.SEED_PATH.read_text(encoding="utf-8"))
    msts = [law["mst_id"] for law in laws]
    assert len(msts) == len(set(msts)), "MST 중복"
    decrees = [law for law in laws if law["law_type"] == "대통령령"]
    assert decrees and all(law["category"] == "공통" for law in decrees), "업종 필터를 걸면 시행령이 빠짐"


def test_collection_does_not_block_the_page():
    fresh()
    only_law("111")
    v = admin_page()
    gate = threading.Event()
    fake_law_api(gate=gate)
    from core.rag import sync
    try:
        v.post("/admin/rag/sync", data={"mode": "force"})
        assert sync.job_status()["running"], "요청 안에서 수집함"
        assert v.get("/admin/rag/status").json()["running"]
        assert not sync.start_job(), "수집이 겹쳐 실행됨"
        assert alerts(v.post("/admin/rag/sync", data={"mode": "sync"})), "진행 중인데 알려주지 않음"
    finally:
        gate.set()
    wait_for_sync()
    assert articles() == 1
    assert not v.get("/admin/rag/status").json()["running"]


# ── A8: 관리자의 법령 키 ──────────────────────────────────────────────────────

def test_admin_sync_uses_the_admins_law_key():
    fresh()
    only_law("111")
    v = admin_page()
    from core import models
    models.update_user_api_keys(models.get_user_by_username("boss")["id"], law_api_key="admin-oc")
    urls = fake_law_api()
    saved = os.environ.pop("LAW_OC_ID")
    try:
        v.post("/admin/rag/sync", data={"mode": "single", "mst_id": "111"})
        wait_for_sync()
    finally:
        os.environ["LAW_OC_ID"] = saved
    assert urls and "OC=admin-oc&" in urls[0], f"내 계정의 키를 쓰지 않음: {urls[:1]}"


def test_sync_without_a_law_key_does_not_start():
    fresh()
    only_law("111")
    v = admin_page()
    urls = fake_law_api()
    saved = os.environ.pop("LAW_OC_ID")
    try:
        page = v.post("/admin/rag/sync", data={"mode": "rebuild"})
    finally:
        os.environ["LAW_OC_ID"] = saved
    assert "API 키" in alerts(page)[0] and not urls
    assert registry() == ["111"], "키가 없는데 법령 목록을 초기화함"


def test_law_api_rejection_reason_is_shown():
    fresh()
    only_law("111")
    v = admin_page()
    body = ("<Response><result>사용자 정보 검증에 실패하였습니다.</result>"
            "<msg>서버장비의 IP주소 및 도메인주소를 등록해 주세요.</msg></Response>").encode()
    collector.requests.get = lambda url, timeout: types.SimpleNamespace(content=body, raise_for_status=lambda: None)
    v.post("/admin/rag/sync", data={"mode": "sync"})
    error = wait_for_sync()["result"]["failed"][0]["error"]
    assert "IP주소 및 도메인주소를 등록" in error, error
    page = v.get("/admin/rag")
    assert "IP주소 및 도메인주소를 등록" in alerts(page)[0], "전부 실패했는데 완료로만 보임"


# ── 법령 목록 화면 ────────────────────────────────────────────────────────────

def test_admin_can_reclassify_a_law():
    fresh()
    law_id = only_law("111")
    cs.upsert_chunks([chunk("1", "본문", mst="111")])
    v = admin_page()
    v.post(f"/admin/laws/{law_id}", data=law_form(law_id, category="업종별", target="제조"))
    from core import models
    law = models.get_law_by_id(law_id)
    assert (law.category, law.sector) == ("업종별", "제조"), (law.category, law.sector)
    assert cs.search("본문", sector="제조") and not cs.search("본문", sector="금융/핀테크"), "검색 색인의 분류가 그대로"


def test_duplicate_mst_and_missing_values_are_reported():
    fresh()
    law_id = only_law("111")
    from core import models
    models.add_law("다른법", "222", "법률", "공통")
    v = admin_page()
    assert "이미 등록된" in alerts(_edit_law(v, law_id, mst="222"))[0]
    new = {"law_name": "새 법", "mst_id": "222", "law_type": "법률", "category": "공통", "target": ""}
    assert "이미 등록된" in alerts(v.post("/admin/laws", data=new))[0]
    assert alerts(v.post("/admin/laws", data={**new, "mst_id": "  "}))
    assert alerts(v.post("/admin/laws", data={**new, "mst_id": "333", "category": "없는 분류"}))
    v.post("/admin/laws", data={**new, "mst_id": "333", "category": "인증별", "target": "ISMS-P"})
    added = next(law for law in models.get_all_laws() if law.mst_id == "333")
    assert (added.cert, added.sector) == ("ISMS-P", None)
    assert "새 법" in v.get("/admin/laws").text


def test_deleting_a_law_removes_its_articles():
    fresh()
    law_id = only_law("111")
    cs.upsert_chunks([chunk("1", "본문", mst="111")])
    admin_page().post(f"/admin/laws/{law_id}/delete")
    from core import models
    assert not models.get_law_by_id(law_id) and articles() == 0


def test_law_screens_are_for_admins_only():
    fresh()
    law_id = only_law("111")
    _, v = signed_in()
    for path in ("/admin/laws", f"/admin/laws/{law_id}", "/admin/rag", "/admin/rag/status"):
        assert v.get(path).status_code == 403, path
    for path in ("/admin/laws", f"/admin/laws/{law_id}", f"/admin/laws/{law_id}/delete", "/admin/rag/sync"):
        assert v.post(path, data={"mode": "rebuild"}).status_code == 403, path
    from core import models
    assert models.get_law_by_id(law_id)


def test_admin_cannot_act_on_own_account():
    fresh()
    user, v = signed_in("boss", "admin")
    for action in ("status", "role", "delete", "reset-otp"):
        assert v.post(f"/admin/users/{user['id']}/{action}", data={"status": "suspended", "role": "user"}).status_code == 400
    other, _ = make_user("bob")
    assert v.post(f"/admin/users/{other['id']}/role", data={"role": "root"}).status_code == 400
    assert v.post("/admin/users/999999/delete").status_code == 404


if __name__ == "__main__":
    run_tests(globals())
