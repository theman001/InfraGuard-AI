"""
core/rag/collector.py — 국가법령 API 조문 수집

- 등록된 MST로 법령ID를 확인한 뒤, 법령ID로 현행(시행 중) 본문 조회 (lawService.do)
- 반환: 조문 XML soup + 시행일자 (변경 감지용)
"""

import os
import time
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

LAW_SERVICE_URL = "https://www.law.go.kr/DRF/lawService.do"
REQUEST_INTERVAL = 0.3   # API 요청 간 최소 간격(초)
TIMEOUT = 30
MAX_RETRY = 3


def fetch_law_xml(mst_id: str, oc_id: str = "") -> tuple[BeautifulSoup, str]:
    """
    단일 법령의 현행(시행 중) 조문 XML을 가져온다.

    MST는 특정 공포본 하나라서 법이 개정돼도 내용이 바뀌지 않는다.
    mst_id는 레지스트리·청크의 고정 키로만 쓰고, 본문은 법령ID로 조회한다.

    Args:
        oc_id: 법령 API 키. 없으면 LAW_OC_ID.

    Returns:
        (soup, effective_date)
        effective_date: "YYYYMMDD" 형식 시행일자. 없으면 빈 문자열.

    Raises:
        ValueError: 법령 API 키 미설정, 요청 실패, XML 파싱 실패, 법령ID 또는 조문 없을 시
    """
    oc_id = oc_id or os.environ.get("LAW_OC_ID", "").strip()
    if not oc_id or oc_id == "your_law_oc_id_here":
        raise ValueError("국가법령 API 키가 없습니다. '내 계정'에 등록하거나 .env의 LAW_OC_ID를 설정하세요.")

    # ponytail: 법령당 요청 2회. 부담되면 law_registry에 법령ID를 저장해 1회로 줄인다.
    found = _get_xml(oc_id, f"target=law&MST={mst_id}", mst_id)
    id_tag = found.find("법령ID")
    if not id_tag:
        # 키를 거부할 때는 사유가 result·msg에 온다 (예: 서버 IP·도메인 미등록)
        said = " ".join(tag.text.strip() for tag in found.find_all(["result", "msg"]))
        raise ValueError(f"MST={mst_id}: {said or '법령ID 없음 (인증키 또는 MST 확인 필요)'}")
    soup = _get_xml(oc_id, f"target=eflaw&ID={id_tag.text.strip()}", mst_id)

    # 조문 존재 여부 확인
    if not soup.find("조문단위"):
        raise ValueError(f"MST={mst_id}: 조문 데이터 없음 (인증키 또는 MST 확인 필요)")

    # 시행일자 추출 — 법령 수준의 시행일자 (첫 번째 조문 기준)
    effective_date = ""
    date_tag = soup.find("시행일자")
    if date_tag:
        effective_date = date_tag.text.strip()

    return soup, effective_date


def _get_xml(oc_id: str, params: str, mst_id: str) -> BeautifulSoup:
    """lawService.do 호출 (재시도 포함)."""
    key = quote(oc_id, safe="")
    url = f"{LAW_SERVICE_URL}?OC={key}&{params}&type=XML"

    for attempt in range(1, MAX_RETRY + 1):
        try:
            resp = requests.get(url, timeout=TIMEOUT)
            resp.raise_for_status()
            break
        except requests.RequestException as e:
            reason = str(e).replace(key, "***")  # 오류 문구의 URL에 인증키가 들어 있다
            if attempt == MAX_RETRY:
                raise ValueError(f"MST={mst_id}: 법령 API 요청 실패 — {reason}") from None
            wait = attempt * 2
            print(f"  [collector] 재시도 {attempt}/{MAX_RETRY} (MST={mst_id}): {reason} — {wait}s 대기")
            time.sleep(wait)

    time.sleep(REQUEST_INTERVAL)
    return BeautifulSoup(resp.content, "lxml-xml")


def get_law_name_from_xml(soup: BeautifulSoup) -> str:
    """XML에서 법령명 추출"""
    tag = soup.find("법령명한글")
    return tag.text.strip() if tag else ""
