"""안내 에이전트(라우터) — 규칙 먼저, 애매할 때만 LLM.

규칙(전환 전 chat_send 평가 순서 그대로 — 분명한 질문은 100% 같은 경로):
  1. multi_topic           → clarify (주제 칩)               [USER·ADMIN]
  2. detect_product_intent → product_agent                   [USER]
  3. detect_fraud_report   → incident_agent                  [USER]
  4. 이체 갈래 미특정       → clarify (즉시·자동·예약 버튼)   [USER]
  5. 그 밖                  → faq_agent                       [USER·ADMIN]

애매함(LLM 분류 1회)을 숫자로 정의:
  규칙 경로 점수 0(→ faq_agent) AND faq_agent 가 근거 부족으로 끝남(outcome no_match | not_found)
  AND 부분 신호 ≥ 1 (상품 종류 단어는 있는데 추천 표지 없음 / 보안 도메인 단어는 있는데 사기 정규식에 안 걸림)
  AND audience == USER AND ROUTER_LLM_FALLBACK=1(코드 기본 0=꺼짐) AND LLM 키 있음
  → 지금 답이 나가는 질문의 경로는 바뀌지 않고, "찾지 못했습니다"로 끝나던 질문만 다시 기회를 얻는다.
  LLM 이 faq 를 고르거나 실패·엉뚱한 답이면 원래 답 그대로.
캐시 키(audience|정규화 질문)·FAQ 묶음 키는 규칙 그대로 — LLM 분류는 캐시(VECTOR 성공 경로) 뒤에만 일어난다.
"""

from __future__ import annotations

import re

from ..config import settings
from ..service.chatbot_fraud_guard import detect_fraud_report
from ..service.chatbot_menu_disambiguation import detect_menu_disambiguation
from ..service.chatbot_multi_topic import _DOMAIN_KEYWORDS, detect_multi_topic
from ..service.chatbot_product_recommender import _PRODUCT_TYPE_KEYWORDS, detect_product_intent
from .llm import ainvoke_llm, is_configured

AMBIGUOUS_OUTCOMES = ("no_match", "not_found")
LLM_CHOICES = ("product", "incident", "faq")

ROUTER_SYSTEM = (
    "너는 다온뱅크 고객 챗봇의 안내 담당이다. 고객 질문을 아래 3가지 중 하나로만 분류한다.\n"
    "- product: 예금·적금·대출·외화 같은 은행 상품 목록이나 추천을 원하는 질문\n"
    "- incident: 보이스피싱·사기·명의도용·모르는 거래 같은 피해·사고를 신고하거나 대처하려는 질문\n"
    "- faq: 그 밖의 이용 방법·약관·용어 설명 질문\n"
    "답은 분류 이름 한 단어만 쓴다."
)


def rule_route(message: str, audience: str) -> dict:
    """규칙 경로. 반환: {"route", "clarify_kind"?, "multi_topics"?, "product_type"?, "menu"?, "partial"}"""
    is_admin = (audience or "USER").upper() == "ADMIN"
    topics = detect_multi_topic(message)
    if topics:
        return {"route": "clarify", "clarify_kind": "multi_topic", "multi_topics": topics}
    ptype = detect_product_intent(message) if not is_admin else None
    if ptype:
        return {"route": "product_agent", "product_type": ptype}
    if not is_admin and detect_fraud_report(message):
        return {"route": "incident_agent"}
    menu = detect_menu_disambiguation(message) if not is_admin else None
    if menu:
        return {"route": "clarify", "clarify_kind": "menu", "menu": menu}
    return {"route": "faq_agent", "partial": partial_signals(message, audience)}


def partial_signals(message: str, audience: str) -> dict:
    """규칙 경로 점수가 0 일 때의 부분 신호. ADMIN 은 상품·사고 경로가 없어 늘 0."""
    if (audience or "USER").upper() == "ADMIN" or not message:
        return {"product": None, "security": False}
    product = None
    for ptype, kws in _PRODUCT_TYPE_KEYWORDS:
        if any(kw in message for kw in kws):
            product = ptype
            break
    low = message.lower()
    security = any(kw.lower() in low for kw in _DOMAIN_KEYWORDS["security"])
    return {"product": product, "security": security}


def is_ambiguous(state: dict) -> bool:
    p = state.get("partial") or {}
    return (
        bool(settings.ROUTER_LLM_FALLBACK)
        and (state.get("audience") or "USER").upper() != "ADMIN"
        and state.get("rule_route") == "faq_agent"
        and state.get("outcome") in AMBIGUOUS_OUTCOMES
        and (bool(p.get("product")) or bool(p.get("security")))
        and is_configured()
    )


def parse_choice(text: str | None) -> str | None:
    found = set(re.findall(r"\b(product|incident|faq)\b", (text or "").lower()))
    return found.pop() if len(found) == 1 else None


async def llm_route(message: str) -> str | None:
    # 라우터 분류에만 짧은 타임아웃 — 늦거나 하루 비용 상한이면 원래 답으로 끝낸다
    from .budget import BudgetReached

    try:
        res = await ainvoke_llm("router", ROUTER_SYSTEM, f"[질문]\n{message}", max_tokens=64,
                                timeout=settings.ROUTER_LLM_TIMEOUT_SEC)
    except BudgetReached:
        return None
    return parse_choice(res.text if res else None)
