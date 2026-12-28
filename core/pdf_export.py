"""
core/pdf_export.py — 법률 자문 보고서 PDF 생성

generate_report_pdf(report, result) → bytes

ReportLab Platypus 직접 사용 (한글 폰트 완전 제어).
"""

import io
import logging
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    HRFlowable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
)


# ─────────────────────────────────────────────────────────────────────────────
# 한글 폰트 등록
# ─────────────────────────────────────────────────────────────────────────────

_FONT_CANDIDATES = [
    # Windows
    r"C:\Windows\Fonts\malgun.ttf",
    r"C:\Windows\Fonts\malgunbd.ttf",
    # Linux — Nanum (apt: fonts-nanum)
    "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
    "/usr/share/fonts/truetype/nanum/NanumBarunGothic.ttf",
    # Linux — Noto CJK (apt: fonts-noto-cjk)
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJKkr-Regular.otf",
    # macOS
    "/System/Library/Fonts/AppleGothic.ttf",
    "/Library/Fonts/AppleGothic.ttf",
    # 프로젝트 로컬 폰트 (fonts/ 폴더에 TTF 배치 시 최우선)
    str(Path(__file__).parent.parent / "fonts" / "NanumGothic.ttf"),
    str(Path(__file__).parent.parent / "fonts" / "malgun.ttf"),
]

_FONT_NAME  = "KoreanFont"
_REGISTERED = False
logger = logging.getLogger(__name__)


def _register_family(regular: str) -> None:
    """regular 글꼴과 같은 폴더의 굵은 글꼴을 함께 등록한다. 없으면 <b>도 보통 글씨."""
    bold = next((path for path in (regular.replace("Gothic.ttf", "GothicBold.ttf"),
                                   regular.replace("malgun.ttf", "malgunbd.ttf"))
                 if path != regular and Path(path).exists()), regular)
    pdfmetrics.registerFont(TTFont(_FONT_NAME, regular))
    pdfmetrics.registerFont(TTFont(f"{_FONT_NAME}-Bold", bold))
    pdfmetrics.registerFontFamily(_FONT_NAME, normal=_FONT_NAME, bold=f"{_FONT_NAME}-Bold",
                                  italic=_FONT_NAME, boldItalic=f"{_FONT_NAME}-Bold")


def _register() -> None:
    """한글 TTF 폰트를 pdfmetrics에 등록. 이미 등록됐으면 스킵."""
    global _REGISTERED, _FONT_NAME
    if _REGISTERED:
        return

    # pdfmetrics에 이미 등록된 경우(핫리로드 등) → 재등록 불필요
    try:
        if _FONT_NAME in pdfmetrics.getRegisteredFontNames():
            _REGISTERED = True
            return
    except Exception:
        pass

    for path in _FONT_CANDIDATES:
        if not Path(path).exists():
            continue
        try:
            _register_family(path)
            _REGISTERED = True
            return
        except Exception:
            continue

    # fallback: Helvetica (한글 깨짐이지만 예외 없이 동작)
    logger.warning("한글 글꼴을 찾지 못해 PDF의 한글이 깨집니다 (apt: fonts-nanum)")
    _FONT_NAME = "Helvetica"
    _REGISTERED = True


# ─────────────────────────────────────────────────────────────────────────────
# 스타일 팩토리
# ─────────────────────────────────────────────────────────────────────────────

def _styles() -> dict:
    _register()
    f = _FONT_NAME
    return {
        "title": ParagraphStyle(
            "title", fontName=f, fontSize=20, leading=28,
            textColor=colors.HexColor("#1a3c6e"), spaceAfter=2,
        ),
        "meta": ParagraphStyle(
            "meta", fontName=f, fontSize=9, leading=13,
            textColor=colors.HexColor("#666666"), spaceAfter=10,
        ),
        "summary": ParagraphStyle(
            "summary", fontName=f, fontSize=10.5, leading=16,
            textColor=colors.HexColor("#1a3c6e"),
            leftIndent=10, rightIndent=10,
        ),
        "h2": ParagraphStyle(
            "h2", fontName=f, fontSize=12, leading=18,
            textColor=colors.HexColor("#1a3c6e"),
            spaceBefore=14, spaceAfter=6, keepWithNext=1,  # 제목만 쪽 바닥에 남지 않게
        ),
        "card_title": ParagraphStyle(
            "card_title", fontName=f, fontSize=10.5, leading=15,
            textColor=colors.HexColor("#1a3c6e"), spaceAfter=3,
        ),
        "body": ParagraphStyle(
            "body", fontName=f, fontSize=10, leading=16, spaceAfter=4,
        ),
        "small": ParagraphStyle(
            "small", fontName=f, fontSize=9, leading=14,
            textColor=colors.HexColor("#555555"),
        ),
        "disclaimer": ParagraphStyle(
            "disclaimer", fontName=f, fontSize=8.5, leading=13,
            textColor=colors.HexColor("#888888"), spaceBefore=10,
        ),
        "warn_body": ParagraphStyle(
            "warn_body", fontName=f, fontSize=10, leading=16,
            textColor=colors.HexColor("#7a5c00"),
        ),
    }


# ─────────────────────────────────────────────────────────────────────────────
# 보조 빌더
# ─────────────────────────────────────────────────────────────────────────────

import re as _re


def _safe(text) -> str:
    """None → 빈 문자열, HTML 이스케이프 + 줄바꿈 → <br/>."""
    return (
        str(text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\n", "<br/>")
    )


def _md(text) -> str:
    """
    마크다운 → ReportLab Paragraph 호환 HTML 변환.
    지원: **bold**, *italic*, `code`, ### 제목(bold 처리).
    """
    t = str(text or "")
    # HTML 이스케이프 먼저
    t = t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    # ### 제목 → bold
    t = _re.sub(r"^#{1,6}\s+(.+)$", r"<b>\1</b>", t, flags=_re.MULTILINE)
    # **bold**
    t = _re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)
    # *italic* (단독 *)
    t = _re.sub(r"\*([^*]+?)\*", r"<i>\1</i>", t)
    # `code`
    t = _re.sub(r"`([^`]+?)`", r"<font face='Courier'>\1</font>", t)
    # 줄바꿈
    t = t.replace("\n", "<br/>")
    return t


def _para(raw, style, prefix: str = "") -> Paragraph:
    """마크다운으로 그린다. 태그가 어긋나 ReportLab이 거부하면 원문 그대로 그린다."""
    try:
        return Paragraph(prefix + _md(raw), style)
    except ValueError:
        return Paragraph(prefix + _safe(raw), style)


def _md_paragraphs(text, style) -> list:
    """
    마크다운 텍스트를 단락별로 분리해 Paragraph 리스트로 반환.
    - 빈 줄로 단락 구분
    - '- ' / '* ' 로 시작하는 줄은 bullet 처리
    """
    bullet_style = ParagraphStyle(
        "bullet_md", parent=style, leftIndent=12, bulletIndent=0, spaceAfter=2,
    )
    elems = []
    for block in _re.split(r"\n{2,}", text.strip()):
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        while lines:
            if table := _table(lines, style):
                elems += [table, Spacer(1, 4)]
                continue
            stripped = lines.pop(0)
            if _re.match(r"^[-*•]\s+", stripped):
                content = _re.sub(r"^[-*•]\s+", "", stripped)
                elems.append(_para(content, bullet_style, "• "))
            else:
                elems.append(_para(stripped, style))
    return elems or [Paragraph("", style)]


_DIVIDER = _re.compile(r"\|?(\s*:?-+:?\s*\|)+(\s*:?-+:?\s*)?")


def _table(lines: list[str], style) -> Table | None:
    """
    lines 앞부분이 마크다운 표(둘째 줄이 |---| 구분 줄)면 표를 만들고 그 줄들을 lines에서 뺀다.
    칸이 8개를 넘으면 폭이 모자라므로 글자 그대로 둔다.
    """
    if len(lines) < 2 or not lines[0].startswith("|") or not _DIVIDER.fullmatch(lines[1]):
        return None
    end = next((i for i, line in enumerate(lines) if not line.startswith("|")), len(lines))
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for i, line in enumerate(lines[:end]) if i != 1]
    width = max(map(len, rows))
    if width > 8:
        return None
    del lines[:end]
    table = Table([[_para(cell, style) for cell in row + [""] * (width - len(row))] for row in rows],
                  colWidths=[155 * mm / width] * width, repeatRows=1)
    table.setStyle(TableStyle([
        ("GRID",       (0, 0), (-1, -1), 0.5, colors.HexColor("#dde3ed")),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef3fa")),
        ("VALIGN",     (0, 0), (-1, -1), "TOP"),
    ]))
    return table


_CARD_INDENT = 9  # 카드 leftPadding과 동일 (포인트)


def _card(title: str, body_lines: list[str], s: dict) -> list:
    """테두리 카드 블록 — 제목 행 + 본문을 각 행으로 분리해 페이지 분할 허용."""
    elems = []
    # 제목 카드
    title_tbl = Table([[_para(title, s["card_title"])]], colWidths=[155 * mm])
    title_tbl.setStyle(TableStyle([
        ("BOX",        (0, 0), (-1, -1), 0.5, colors.HexColor("#dde3ed")),
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#eef3fa")),
        ("TOPPADDING",    (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING",   (0, 0), (-1, -1), _CARD_INDENT),
        ("RIGHTPADDING",  (0, 0), (-1, -1), _CARD_INDENT),
    ]))
    elems.append(title_tbl)
    elems.append(Spacer(1, 4))
    # 본문: 카드와 동일한 들여쓰기 + 마크다운 렌더링
    body_style = ParagraphStyle(
        "body_indented",
        parent=s["body"],
        leftIndent=_CARD_INDENT,
        rightIndent=_CARD_INDENT,
    )
    for raw in body_lines:
        elems += _md_paragraphs(raw, body_style)
    elems.append(Spacer(1, 8))
    return elems


def _warn_card(lines: list[str], s: dict) -> list:
    """회색지대 경고 — 노란 상자 하나. 제목은 구역 제목(4.)이 맡는다."""
    inset = 9.5 * mm - 6 + _CARD_INDENT  # 가운데 놓인 155mm 카드와 가장자리를 맞춘다 (6 = 프레임 여백)
    box = ParagraphStyle(
        "warn_box", parent=s["warn_body"], leftIndent=inset, rightIndent=inset,
        backColor=colors.HexColor("#fff8e1"), borderColor=colors.HexColor("#f0c040"),
        borderWidth=0.8, borderPadding=_CARD_INDENT, spaceBefore=12, spaceAfter=18,
    )
    # 표가 아니라 단락 하나라서, 길면 다음 쪽으로 이어진다
    def paragraph(markup) -> Paragraph:
        items = ["• " + markup(line) for line in lines]
        return Paragraph("<br/>".join(items + ["위 사유로 인해 외부 법률 전문가 자문을 권고합니다."]), box)

    try:
        return [paragraph(_md)]
    except ValueError:  # 태그가 어긋난 마크다운은 글자 그대로
        return [paragraph(_safe)]


def _summary_card(text: str, s: dict) -> list:
    """요약 박스 — 짧은 텍스트이므로 Table 유지."""
    tbl = Table(
        [[Paragraph(f"<b>요청 요약:</b>  {_safe(text)}", s["summary"])]],
        colWidths=[155 * mm],
    )
    tbl.setStyle(TableStyle([
        ("BOX",      (0, 0), (-1, -1), 1, colors.HexColor("#1a3c6e")),
        ("LEFTPADDING",  (0, 0), (-1, -1), 12),
        ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING",   (0, 0), (-1, -1), 9),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 9),
        ("BACKGROUND",   (0, 0), (-1, -1), colors.HexColor("#eef4fb")),
    ]))
    return [tbl, Spacer(1, 10)]


# ─────────────────────────────────────────────────────────────────────────────
# 공개 API
# ─────────────────────────────────────────────────────────────────────────────

def generate_report_pdf(report: dict, result: dict, context: list[str] | None = None) -> bytes:
    """
    보고서 dict + 결과 dict → PDF bytes.

    Args:
        report: DB에서 조회한 report row (dict)
        result: json.loads(report["result"]) 결과
        context: 자문 당시의 회사 컨텍스트 ["항목: 값", ...]

    Returns:
        PDF 바이트

    Raises:
        RuntimeError: PDF 변환 실패 시
    """
    _register()
    s = _styles()

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=18 * mm, rightMargin=18 * mm,
        topMargin=20 * mm, bottomMargin=20 * mm,
        title="법률 자문 보고서",
    )

    date_str = (report.get("created_at") or "")[:10] or "-"
    story = []

    # ── 헤더 ────────────────────────────────────────────────────────────────
    story.append(Paragraph("법률 자문 보고서", s["title"]))
    story.append(Paragraph(f"작성일: {date_str}", s["meta"]))
    story.append(HRFlowable(width="100%", thickness=2,
                             color=colors.HexColor("#1a3c6e"), spaceAfter=10))

    # ── 요약 ────────────────────────────────────────────────────────────────
    summary = result.get("summary") or report.get("summary") or ""
    story += _summary_card(summary, s)
    if failed := result.get("failed_searches"):
        story.append(Paragraph(f"※ {_safe('·'.join(failed))} 검색에 실패한 적이 있어 "
                               "결과에 빠진 내용이 있을 수 있습니다.", s["small"]))

    if context:
        story.append(Paragraph("회사 컨텍스트", s["h2"]))
        story.append(Paragraph(_safe(" · ".join(context)), s["small"]))

    # ── 1. 적용 법령 ─────────────────────────────────────────────────────────
    story.append(Paragraph("1. 적용 법령", s["h2"]))
    laws = result.get("applicable_laws", [])
    if laws:
        for law in laws:
            title = f"{law.get('law_name','')}  {law.get('article','')}"
            content = law.get("content", "")
            story += _card(title, [content], s)
    else:
        story.append(Paragraph("해당 법령 없음", s["small"]))

    # ── 2. 관련 판례 ─────────────────────────────────────────────────────────
    story.append(Paragraph("2. 관련 판례", s["h2"]))
    precs = result.get("precedents", [])
    if precs:
        for p in precs:
            lines = []
            if p.get("summary"):
                lines.append(f"**판결 요지:** {p['summary']}")
            if p.get("relevance"):
                lines.append(f"**관련성:** {p['relevance']}")
            story += _card(p.get("case_no") or "판례", lines, s)
    else:
        story.append(Paragraph("관련 판례 없음", s["small"]))

    # ── 3. 결론 ──────────────────────────────────────────────────────────────
    story.append(Paragraph("3. 결론", s["h2"]))
    conclusion = result.get("conclusion", "")
    if conclusion:
        story += _md_paragraphs(conclusion, s["body"])
        story.append(Spacer(1, 6))
    else:
        story.append(Paragraph("-", s["small"]))

    # ── 4. 회색지대 (있을 때만) ───────────────────────────────────────────────
    gray_areas = result.get("gray_areas", [])
    if gray_areas:
        story.append(Paragraph("4. 불확실 영역 (회색지대)", s["h2"]))
        story += _warn_card(gray_areas, s)

    # ── 5. 자문 요청 원문 ─────────────────────────────────────────────────────
    prompt_text = report.get("prompt", "")
    if prompt_text:
        story.append(Paragraph("자문 요청 원문", s["h2"]))
        story += _md_paragraphs(prompt_text, s["small"])
        story.append(Spacer(1, 6))

    # ── 면책 고지 ─────────────────────────────────────────────────────────────
    story.append(HRFlowable(width="100%", thickness=0.5,
                             color=colors.HexColor("#cccccc"), spaceBefore=14))
    story.append(Paragraph(
        "본 보고서는 법적 효력이 없으며 참고용입니다. "
        "중요 사안은 반드시 법률 전문가 상담을 받으시기 바랍니다.",
        s["disclaimer"],
    ))

    try:
        doc.build(story)
    except Exception as e:
        raise RuntimeError(f"PDF 생성 실패: {e}") from e

    return buf.getvalue()
