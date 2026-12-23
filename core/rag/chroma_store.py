"""
core/rag/chroma_store.py — ChromaDB 저장/조회/업데이트

컬렉션명: legal_advisory
저장 단위: 조(Article). 임베딩 모델이 긴 입력의 뒤를 버리므로 조문마다 벡터를 여러 개 둔다.
  - 벡터: 조문의 겹치는 조각 하나 / 문서: 조문 전체 / metadata.parent: 조문 ID

변경 감지 (sync_law_chunks):
- 법령 단위 증분 동기화: 추가/수정/삭제 조문만 처리
- 전체 법령 삭제 후 재삽입 방식 사용 안 함
"""

import os
from pathlib import Path

import chromadb
from chromadb.config import Settings

from core.rag.chunker import LawChunk
from core.rag.embedder import embed_texts, embed_query

_DEFAULT_CHROMA = Path(__file__).parent.parent.parent / "data" / "chroma_db"
CHROMA_PATH = Path(os.environ.get("CHROMA_PATH", str(_DEFAULT_CHROMA)))
COLLECTION_NAME = os.environ.get("CHROMA_COLLECTION", "legal_advisory")
UPSERT_BATCH = 100

# ponytail: 토큰 대신 글자 수로 자른다. 개인정보 보호법 124개 조문에서 128토큰 초과 0 (최대 126).
#           모델을 바꾸면 다시 잰다.
_WINDOW_CHARS = 200  # 머리글(법령명 조문라벨) 포함
_OVERLAP = 30
_OVERFETCH = 10      # 한 조문의 조각 여러 개가 상위를 차지해도 결과 수를 채우도록

_client = None


def _get_client():
    """
    CHROMA_HOST가 있으면 Chroma 서버에 접속(Docker: API·Streamlit 두 프로세스가 공유),
    없으면 내장 모드(단일 프로세스 전용).
    """
    global _client
    if _client is None:
        settings = Settings(anonymized_telemetry=False)
        host = os.environ.get("CHROMA_HOST")
        if host:
            port = int(os.environ.get("CHROMA_PORT", "8000"))
            _client = chromadb.HttpClient(host=host, port=port, settings=settings)
        else:
            CHROMA_PATH.mkdir(parents=True, exist_ok=True)
            _client = chromadb.PersistentClient(path=str(CHROMA_PATH), settings=settings)
    return _client


def _get_collection():
    # 핸들은 캐시하지 않는다: 다른 프로세스가 초기화하면 컬렉션 ID가 바뀐다.
    return _get_client().get_or_create_collection(
        name=COLLECTION_NAME,
        metadata={"hnsw:space": "cosine"},
    )


def _windows(chunk: LawChunk) -> list[str]:
    """임베딩할 조각들. 각 조각 앞에 법령명·조문라벨을 붙인다."""
    header = " ".join(f"{chunk.law_name} {chunk.article_label}".split())
    body = chunk.full_text.removeprefix(header).strip()
    size = max(_WINDOW_CHARS - len(header), 80)
    return [f"{header} {body[i:i + size]}".strip()
            for i in range(0, max(len(body) - _OVERLAP, 1), size - _OVERLAP)]


def _rows(chunks: list[LawChunk]) -> dict[str, tuple[str, dict, str]]:
    """벡터 ID → (조문 전체, 메타데이터, 임베딩할 조각). 첫 조각의 ID는 chunk_id 그대로."""
    rows = {}
    for c in chunks:
        meta = {
            "law_name":      c.law_name,
            "mst_id":        c.mst_id,
            "law_type":      c.law_type,
            "article_no":    c.article_no,
            "article_title": c.article_title,
            "article_label": c.article_label,
            "effective_date":c.effective_date,
            "category":      c.category,
            "sector":        c.sector,
            "cert":          c.cert,
            "parent":        c.chunk_id,
        }
        for i, piece in enumerate(_windows(c)):
            rows[f"{c.chunk_id}~{i}" if i else c.chunk_id] = (c.full_text, meta, piece)
    return rows


def _write(col, rows: dict) -> None:
    ids = list(rows)
    for start in range(0, len(ids), UPSERT_BATCH):
        batch = ids[start: start + UPSERT_BATCH]
        col.upsert(
            ids        = batch,
            embeddings = embed_texts([rows[i][2] for i in batch]),
            documents  = [rows[i][0] for i in batch],
            metadatas  = [rows[i][1] for i in batch],
        )


def upsert_chunks(chunks: list[LawChunk]) -> int:
    """조문 리스트를 upsert. 기존 동일 ID 존재 시 덮어씀. 반환값: 조문 수."""
    if chunks:
        _write(_get_collection(), _rows(chunks))
    return len(chunks)


def delete_by_mst_id(mst_id: str) -> int:
    """특정 법령(mst_id)의 청크 전체 삭제. 반환값: 삭제된 수."""
    col = _get_collection()
    results = col.get(where={"mst_id": mst_id})
    ids = results.get("ids", [])
    if ids:
        col.delete(ids=ids)
    return len(ids)


def sync_law_chunks(mst_id: str, new_chunks: list[LawChunk], rebuild: bool = False) -> dict:
    """
    법령 단위 증분 동기화.

    본문이나 메타데이터가 달라진 조문만 다시 쓰고, 없어진 조문·조각은 지운다.
    rebuild면 같아도 전부 다시 임베딩한다.

    Returns:
        {"inserted": n, "updated": n, "deleted": n, "unchanged": n}  (조문 수)
    """
    col = _get_collection()
    old = col.get(where={"mst_id": mst_id}, include=["documents", "metadatas"])
    before = {i: (doc, meta) for i, doc, meta in zip(old["ids"], old["documents"], old["metadatas"])}
    after = _rows(new_chunks)
    changed = {i: row for i, row in after.items() if rebuild or before.get(i) != row[:2]}
    stale = [i for i in before if i not in after]

    _write(col, changed)  # 새 조각을 먼저 쓰고 지워야 도중에 실패해도 검색이 비지 않는다
    if stale:
        col.delete(ids=stale)

    old_articles = {meta.get("parent", i) for i, (_, meta) in before.items()}
    new_articles = {c.chunk_id for c in new_chunks}
    touched = {row[1]["parent"] for row in changed.values()} | {before[i][1].get("parent", i) for i in stale}
    inserted = new_articles - old_articles
    updated = (touched & new_articles) - inserted
    return {
        "inserted": len(inserted),
        "updated": len(updated),
        "deleted": len(old_articles - new_articles),
        "unchanged": len(new_articles) - len(inserted) - len(updated),
    }


def update_law_metadata(mst_id: str, **fields: str) -> None:
    """재임베딩 없이 법령 조문의 분류를 바꾼다."""
    col = _get_collection()
    got = col.get(where={"mst_id": mst_id}, include=["metadatas"])
    if got["ids"]:
        col.update(ids=got["ids"], metadatas=[{**meta, **fields} for meta in got["metadatas"]])


def has_law(mst_id: str) -> bool:
    return bool(_get_collection().get(where={"mst_id": mst_id}, limit=1, include=[])["ids"])


def delete_unregistered(mst_ids: set[str]) -> None:
    """mst_ids에 없는 법령의 조문을 지운다."""
    if mst_ids:
        _get_collection().delete(where={"mst_id": {"$nin": sorted(mst_ids)}})


def search(
    query: str,
    n_results: int = 5,
    sector: str | None = None,
    cert: str | None = None,
    law_type: str | None = None,
) -> list[dict]:
    """
    자연어 쿼리 + 메타데이터 필터로 관련 조문 검색.

    필터 원칙:
    - sector/cert가 없으면 전체 법령에서 검색
    - sector/cert가 있으면 공통 법령 + 해당 업종/인증 법령 ($or 조건)
    - law_type은 위 조건에 추가로 $and 적용 (특정 법률 유형 한정 시)

    Returns:
        [{"law_name", "article_label", "full_text", "effective_date",
          "mst_id", "distance"}, ...]  조문당 1건
    """
    col = _get_collection()
    query_vec = embed_query(query)

    extra = [{key: {"$eq": value}} for key, value in (("sector", sector), ("cert", cert)) if value]
    where = {"$or": [{"category": {"$eq": "공통"}}, *extra]} if extra else None
    if law_type:
        clause = {"law_type": {"$eq": law_type}}
        where = {"$and": [where, clause]} if where else clause

    kwargs = {
        "query_embeddings": [query_vec],
        "n_results": n_results * _OVERFETCH,
        "include": ["documents", "metadatas", "distances"],
    }
    if where:
        kwargs["where"] = where

    results = col.query(**kwargs)

    output, seen = [], set()
    for vector_id, doc, meta, dist in zip(
        results["ids"][0],
        results["documents"][0],
        results["metadatas"][0],
        results["distances"][0],
    ):
        article = meta.get("parent", vector_id)
        if article in seen:  # 거리순이므로 처음 나온 조각이 그 조문의 최솟값
            continue
        seen.add(article)
        output.append({
            "law_name":      meta.get("law_name", ""),
            "article_label": meta.get("article_label", ""),
            "article_no":    meta.get("article_no", ""),
            "full_text":     doc,
            "effective_date":meta.get("effective_date", ""),
            "mst_id":        meta.get("mst_id", ""),
            "distance":      dist,
        })
        if len(output) == n_results:
            break

    return output


def get_article(article_no: str, *, mst_id: str = "", law_name: str = "") -> dict | None:
    """조문 하나 {"article_label", "full_text", "effective_date"}. 없으면 None."""
    law = {"mst_id": mst_id} if mst_id else {"law_name": law_name}
    got = _get_collection().get(where={"$and": [law, {"article_no": article_no}]}, limit=1,
                                include=["documents", "metadatas"])
    if not got["ids"]:
        return None
    meta = got["metadatas"][0]
    return {"article_label": meta.get("article_label", ""), "full_text": got["documents"][0],
            "effective_date": meta.get("effective_date", "")}


def get_collection_count() -> int:
    """저장된 조문 수 (벡터 수가 아니다)."""
    return sum("~" not in i for i in _get_collection().get(include=[])["ids"])
