"""그래프 상태 (LangGraph StateGraph 의 TypedDict)."""

from __future__ import annotations

from typing import Any, TypedDict


class ChatState(TypedDict, total=False):
    # 입력 (chat_send 가 채움)
    customer_no: int
    message: str
    audience: str            # USER | ADMIN
    session_id: int
    tokens: Any              # TokenService (doc_token 발급용 — 도구가 아니라 정해진 코드에서만 씀)
    requested: tuple[str, str] | None  # 사용자가 고른 모델 (제공사, 모델). None 이면 자동(관리자 1순위)
    user_type: str           # admin | member | demo

    # 라우팅
    rule_route: str | None   # 규칙으로 정한 경로 (clarify | product_agent | incident_agent | faq_agent)
    route: str | None        # 최종 경로
    clarify_kind: str | None  # multi_topic | menu
    multi_topics: list[str] | None
    menu: dict | None
    product_type: str | None
    partial: dict | None     # 부분 신호 {"product": 상품 종류|None, "security": bool}
    llm_route: str | None    # router_llm 이 고른 값 (product | incident | faq | None)

    # 결과
    outcome: str | None      # 결과 코드 (AI_AGENT_RUN.OUTCOME)
    reply: dict | None       # assistant_message 본문 조각 (message_id·created_at 제외)
    store: dict | None       # finalize 가 DB 에 쓸 값: tier, sources_json, llm_log
    after: dict | None       # 커밋 뒤 할 일: llm_event(Kafka), eval(답변 평가 payload)

    # finalize 결과
    assistant_message: dict | None


class SingleState(TypedDict, total=False):
    """노드 1개짜리 그래프(이상거래 설명 · FAQ 초안 · 답변 평가) 공용."""
    inputs: dict
    result: Any
