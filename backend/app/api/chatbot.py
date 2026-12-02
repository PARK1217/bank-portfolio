"""챗봇 라우터 — CB-001~007 (LLM 없이 키워드 기반 3-tier 시뮬).

엔드포인트:
  /chatbot/messages           POST  — 메시지 전송 + 답변 (CB-001)
  /chatbot/faq                GET   — FAQ 목록 (CB-002)
  /chatbot/terms/search       GET   — 약관 검색 (CB-003)
  /chatbot/sources/{doc_token} GET  — 출처 조회 (CB-005)
  /chatbot/feedback           POST  — 응답 피드백 (CB-007)
"""

from __future__ import annotations

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query

from ..schema.chatbot import (
    ChatAction,
    ChatFeedbackRequest,
    ChatMessageItem,
    ChatModelRef,
    ChatModelsResponse,
    ChatSendRequest,
    ChatSendResponse,
    ChatSourceClause,
    ChatSourceRef,
    ChatSourceResponse,
    ChatSuggestionItem,
    ChatSuggestionsResponse,
    FaqItem,
    FaqListResponse,
    TermsSearchItem,
    TermsSearchResponse,
)
from ..service.auth import CurrentCustomer, current_customer, get_token_service
from ..service.chatbot import (
    chat_send,
    get_session,
    get_source,
    list_faq,
    list_sessions,
    search_terms,
)
from ..service.chatbot_feedback import submit_feedback_db
from ..service.chatbot_redact import (
    redact_assistant_message,
    redact_for_user,
    redact_source_detail,
)
from ..service.chatbot_suggestions import list_personalized_suggestions
from ..service.token import TokenService

router = APIRouter(prefix="/chatbot", tags=["chatbot"])
log = structlog.get_logger("chatbot")


def _to_msg(m: dict) -> ChatMessageItem:
    return ChatMessageItem(
        message_id=m["message_id"],
        role_cd=m["role_cd"],
        content=m["content"],
        rag_tier_cd=m["rag_tier_cd"],
        sources=[ChatSourceRef(**s) for s in m["sources"]],
        actions=[ChatAction(**a) for a in (m.get("actions") or [])],
        confidence=m["confidence"],
        follow_up_questions=m.get("follow_up_questions") or [],
        intent=m.get("intent"),
        created_at=m["created_at"],
        route=m.get("route"),
        run_id=m.get("run_id"),
        model_used=ChatModelRef(**m["model_used"]) if m.get("model_used") else None,
        retry_models=[ChatModelRef(**r) for r in (m.get("retry_models") or [])],
        budget_reached=bool(m.get("budget_reached")),
    )


@router.post("/messages", response_model=ChatSendResponse)
async def send_message(
    req: ChatSendRequest,
    user: CurrentCustomer = Depends(current_customer),
    tokens: TokenService = Depends(get_token_service),
) -> ChatSendResponse:
    try:
        result = await chat_send(user.customer_no, req.message, req.session_id, tokens,
                                 model=req.model.model_dump() if req.model else None)
    except PermissionError:
        raise HTTPException(status_code=403, detail={"code": "E_MODEL_NOT_ALLOWED",
                                                     "message": "고를 수 없는 답변 모델입니다."})
    # USER 챗봇 — 내부 화면 코드(SCR-XX-NNN) 정리
    redact_assistant_message(result.get("assistant_message"))
    log.info(
        "chat_message",
        session_id=result["session_id"],
        tier=result["assistant_message"]["rag_tier_cd"],
        confidence=result["assistant_message"]["confidence"],
    )
    return ChatSendResponse(
        session_id=result["session_id"],
        user_message=_to_msg(result["user_message"]),
        assistant_message=_to_msg(result["assistant_message"]),
    )


@router.get("/models", response_model=ChatModelsResponse)
async def get_chat_models(user: CurrentCustomer = Depends(current_customer)) -> ChatModelsResponse:
    """고객 챗봇 「답변 모델: 자동 ▾」 칩 — 관리자가 허용한 모델 중 싼 모델만."""
    from ..agents import budget
    from ..agents.user_models import allowed, user_type_of
    from ..db import get_pool

    ut = user_type_of(user.customer_no, "USER")
    st = await budget.status(get_pool())
    return ChatModelsResponse(models=[ChatModelRef(**m) for m in allowed(ut)], budget_reached=st["reached"])


@router.get("/faq", response_model=FaqListResponse)
async def get_faq(
    category: str | None = Query(None),
    user: CurrentCustomer = Depends(current_customer),
) -> FaqListResponse:
    items = list_faq(category)
    return FaqListResponse(
        category=category,
        items=[FaqItem(**i) for i in items],
    )


@router.get("/terms/search", response_model=TermsSearchResponse)
async def get_terms_search(
    q: str = Query(..., min_length=1),
    user: CurrentCustomer = Depends(current_customer),
    tokens: TokenService = Depends(get_token_service),
) -> TermsSearchResponse:
    items = await search_terms(q, tokens, user.customer_no)
    return TermsSearchResponse(
        query=q,
        items=[TermsSearchItem(**i) for i in items],
    )


@router.get("/sources/{doc_token}", response_model=ChatSourceResponse)
async def get_chat_source(
    doc_token: str,
    user: CurrentCustomer = Depends(current_customer),
    tokens: TokenService = Depends(get_token_service),
) -> ChatSourceResponse:
    src = await get_source(doc_token, tokens, user.customer_no)
    redact_source_detail(src)
    return ChatSourceResponse(
        doc_token=src["doc_token"],
        terms_id=src["terms_id"],
        title=src["title"],
        version=src["version"],
        effective_date=src["effective_date"],
        clauses=[ChatSourceClause(**c) for c in src["clauses"]],
    )


@router.post("/feedback")
async def post_feedback(
    req: ChatFeedbackRequest,
    user: CurrentCustomer = Depends(current_customer),
) -> dict:
    await submit_feedback_db(
        user.customer_no,
        req.message_id,
        req.rating,
        req.comment,
        audience_cd="USER",
        issue_category=req.issue_category,
    )
    return {"received": True}


# ---------------------------------------------------------------------------
# 세션 목록·상세 (SCR-CB-004 history + chat 페이지의 기존 세션 히스토리 로드)
# ---------------------------------------------------------------------------

@router.get("/sessions")
async def get_sessions_list(
    q: str | None = Query(default=None, max_length=100, description="대화 본문 부분일치"),
    user: CurrentCustomer = Depends(current_customer),
) -> dict:
    items = await list_sessions(user.customer_no, q=q)
    # USER history 화면 미리보기 본문에도 내부 코드 정리 (응답·detail 과 일관).
    # list_sessions 반환 키는 last_message_snippet / first_user_snippet.
    for it in items:
        if it.get("last_message_snippet"):
            it["last_message_snippet"] = redact_for_user(it["last_message_snippet"])
        if it.get("first_user_snippet"):
            it["first_user_snippet"] = redact_for_user(it["first_user_snippet"])
    return {"sessions": items}


@router.get("/sessions/{session_id}")
async def get_session_detail(
    session_id: int,
    user: CurrentCustomer = Depends(current_customer),
    tokens: TokenService = Depends(get_token_service),
) -> dict:
    result = await get_session(user.customer_no, session_id, tokens)
    # USER 챗봇 — 히스토리 메시지의 내부 코드 정리 (새 응답과 일관성)
    for m in (result.get("messages") or []):
        if m.get("role_cd") == "ASSISTANT":
            redact_assistant_message(m)
    return result


# ---------------------------------------------------------------------------
# 프론트 path 별칭 — 화면이 호출하는 path 와 백엔드 path 가 어긋난 케이스 정합
# ---------------------------------------------------------------------------

@router.get("/terms-search", response_model=TermsSearchResponse)
async def get_terms_search_alias(
    query: str = Query(..., min_length=1),
    user: CurrentCustomer = Depends(current_customer),
    tokens: TokenService = Depends(get_token_service),
) -> TermsSearchResponse:
    """frontend `chatbot/terms-search/page.tsx` 가 `?query=` 로 호출하는 경로."""
    items = await search_terms(query, tokens, user.customer_no)
    return TermsSearchResponse(
        query=query,
        items=[TermsSearchItem(**i) for i in items],
    )


@router.get("/source/{doc_token}", response_model=ChatSourceResponse)
async def get_chat_source_alias(
    doc_token: str,
    user: CurrentCustomer = Depends(current_customer),
    tokens: TokenService = Depends(get_token_service),
) -> ChatSourceResponse:
    """frontend `chatbot/source/[docToken]/page.tsx` 가 단수형으로 호출."""
    src = await get_source(doc_token, tokens, user.customer_no)
    redact_source_detail(src)
    return ChatSourceResponse(
        doc_token=src["doc_token"],
        terms_id=src["terms_id"],
        title=src["title"],
        version=src["version"],
        effective_date=src["effective_date"],
        clauses=[ChatSourceClause(**c) for c in src["clauses"]],
    )


# ---------------------------------------------------------------------------
# 상담원 연결 (SCR-CB-006 handoff) — 시연용 mock
# ---------------------------------------------------------------------------

@router.post("/handoff")
async def post_handoff(
    body: dict,
    user: CurrentCustomer = Depends(current_customer),
) -> dict:
    """상담원 연결 신청 mock. COMPLAINT 시스템 전체가 미구현이라 token 만 반환.

    실제 흐름이 동작하려면 backend 의 `complaints` 라우터 + COMPLAINT 테이블 시드 필요.
    프론트 `/complaints/{token}` 페이지는 backend 미구현으로 404 떨어짐 (WORKBOARD 인계).
    """
    import uuid
    complaint_token = uuid.uuid4().hex
    log.info(
        "chatbot_handoff_mock",
        customer_no=user.customer_no,
        session_id=body.get("session_id"),
        category=body.get("category"),
        content_len=len(body.get("content") or ""),
        complaint_token=complaint_token,
    )
    return {"complaint_token": complaint_token}


@router.get("/suggestions", response_model=ChatSuggestionsResponse)
async def get_suggestions(
    user: CurrentCustomer = Depends(current_customer),
    limit: int = Query(4, ge=1, le=8),
) -> ChatSuggestionsResponse:
    """EmptyState 개인화 추천 — 보유 패턴(예금/적금/대출/자동이체) 시그널 기반."""
    items = await list_personalized_suggestions(user.customer_no, limit=limit)
    return ChatSuggestionsResponse(items=[ChatSuggestionItem(**i) for i in items])