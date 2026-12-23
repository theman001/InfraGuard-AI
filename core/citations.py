"""
core/citations.py — 자문이 인용한 조문의 저장된 원문 찾기

모델이 적은 조문 요약을 사용자가 원문과 대조할 수 있게 한다.
"""

import re

from core.models import get_all_laws

_ARTICLE = re.compile(r"제\s*(\d+)\s*조(?:\s*의\s*(\d+))?")


def find_article(law_name: str, article: str) -> dict | None:
    """
    "제15조(수집) 제1항" 같은 표기에서 조문을 찾는다. 여러 조문을 적었으면 첫 번째만 본다.
    법령명은 띄어쓰기가 달라도 된다. 수집하지 않은 법령·조문이면 None.
    """
    found = _ARTICLE.search(article or "")
    if not found or not law_name:
        return None
    number = found[1] + (f"의{found[2]}" if found[2] else "")
    wanted = law_name.replace(" ", "")
    mst_id = next((law.mst_id for law in get_all_laws() if law.law_name.replace(" ", "") == wanted), "")

    from core.rag import chroma_store as store
    return store.get_article(number, mst_id=mst_id, law_name=law_name)
