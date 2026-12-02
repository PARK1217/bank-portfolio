"""관리자 챗봇 라우터 — 직원 업무 어시스턴트.

설계 — RBAC B 방식 (메모리 admin-chatbot-rbac-design):
- 5001 (관리자 콘솔) 에서만 사용 — ADMIN JWT 필수
- `chat_send(audience='ADMIN')` 호출 → AUDIENCE_CD IN ('USER','ADMIN','BOTH') 검색
- 직원 SOP/규정/법령 톤 system prompt
- `/api/admin/chatbot/*` 라우트 → AdminAuditMiddleware 가 자동 ACTION_CD='CHATBOT_QUERY' 적재
- 세션은 ADMIN 호출에서도 같은 AI_CHATBOT_SESSION 테이블 사용 — customer_no 컬럼에 employee_no 매핑
  (시연용; 운영 시 별도 ADMIN_CHATBOT_SESSION 테이블 분리 권장)
"""

from __future__ import annotations

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ..schema.chatbot import (
    ChatAction,
    ChatFeedbackRequest,
    ChatMessageItem,
    ChatModelRef,
    ChatModelsResponse,
    ChatSendRequest,
    ChatSendResponse,
    ChatSourceRef,
)
from ..service.admin_auth import CurrentAdmin, require_admin
from ..service.auth import get_token_service
from ..service.chatbot import chat_send, get_session, get_source, list_sessions
from ..service.chatbot_feedback import submit_feedback_db
from ..service.token import TokenService

router = APIRouter(prefix="/admin/chatbot", tags=["admin-chatbot"])
log = structlog.get_logger("admin_chatbot")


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


# 직원 → AI_CHATBOT_SESSION.CUSTOMER_NO 매핑 — 시연용 EMPLOYEE_NO 해시
# (운영 시 별도 테이블 분리 권장)
def _employee_session_id(employee_no: str) -> int:
    # ADMIN001 / AUDIT001 등 → 99_xxxxxx (예약 영역, 999000~999999)
    h = 0
    for c in employee_no:
        h = (h * 31 + ord(c)) & 0xFFFF
    return 990000 + (h % 9999)


@router.post("/messages", response_model=ChatSendResponse)
async def send_message(
    req: ChatSendRequest,
    request: Request,
    admin: CurrentAdmin = Depends(require_admin),
    tokens: TokenService = Depends(get_token_service),
) -> ChatSendResponse:
    pseudo_customer_no = _employee_session_id(admin.employee_no)
    try:
        result = await chat_send(
            customer_no=pseudo_customer_no,
            message=req.message,
            session_id=req.session_id,
            tokens=tokens,
            audience="ADMIN",
            model=req.model.model_dump() if req.model else None,
        )
    except PermissionError:
        raise HTTPException(status_code=403, detail={"code": "E_MODEL_NOT_ALLOWED",
                                                     "message": "고를 수 없는 답변 모델입니다."})
    asst = result["assistant_message"]
    # 감사로그 AFTER_JSON 채움 — 미들웨어가 적재
    request.state.audit_after = {
        "session_id": result["session_id"],
        "question": req.message[:500],
        "answer_snippet": (asst.get("content") or "")[:1000],
        "rag_tier_cd": asst.get("rag_tier_cd"),
        "confidence": asst.get("confidence"),
        "source_count": len(asst.get("sources") or []),
        "follow_up_count": len(asst.get("follow_up_questions") or []),
    }
    log.info(
        "admin_chat_message",
        employee_no=admin.employee_no,
        session_id=result["session_id"],
        tier=asst["rag_tier_cd"],
        confidence=asst["confidence"],
    )
    return ChatSendResponse(
        session_id=result["session_id"],
        user_message=_to_msg(result["user_message"]),
        assistant_message=_to_msg(result["assistant_message"]),
    )


@router.get("/models", response_model=ChatModelsResponse)
async def get_admin_chat_models(admin: CurrentAdmin = Depends(require_admin)) -> ChatModelsResponse:
    """AI 업무 도우미 「답변 모델: 자동 ▾」 칩 — 관리자가 허용한 모델 전부(실제 이름)."""
    from ..agents import budget
    from ..agents.user_models import allowed
    from ..db import get_pool

    st = await budget.status(get_pool())
    return ChatModelsResponse(models=[ChatModelRef(**m) for m in allowed("admin")], budget_reached=st["reached"])


@router.get("/sessions")
async def get_my_sessions(
    q: str | None = Query(None, max_length=100, description="메시지 본문 부분일치"),
    admin: CurrentAdmin = Depends(require_admin),
) -> dict:
    pseudo_customer_no = _employee_session_id(admin.employee_no)
    items = await list_sessions(pseudo_customer_no, q=q)
    return {"items": items, "total": len(items)}


@router.get("/sessions/{session_id}")
async def get_my_session_detail(
    session_id: int,
    admin: CurrentAdmin = Depends(require_admin),
    tokens: TokenService = Depends(get_token_service),
) -> dict:
    pseudo_customer_no = _employee_session_id(admin.employee_no)
    return await get_session(pseudo_customer_no, session_id, tokens)


@router.get("/source/{doc_token}")
async def get_admin_source(
    doc_token: str,
    admin: CurrentAdmin = Depends(require_admin),
    tokens: TokenService = Depends(get_token_service),
) -> dict:
    """근거 전문 — 챗봇 sources 카드 클릭 → modal 본문. token 발급은 admin pseudo_no 기준."""
    pseudo_customer_no = _employee_session_id(admin.employee_no)
    return await get_source(doc_token, tokens, pseudo_customer_no)


# ---------------------------------------------------------------------------
# 피드백 — 👍/👎 + 카테고리 + 자유 입력 (관리자 챗봇 신호 수집)
# ---------------------------------------------------------------------------

@router.post("/feedback")
async def post_admin_feedback(
    req: ChatFeedbackRequest,
    admin: CurrentAdmin = Depends(require_admin),
) -> dict:
    pseudo_customer_no = _employee_session_id(admin.employee_no)
    await submit_feedback_db(
        pseudo_customer_no,
        req.message_id,
        req.rating,
        req.comment,
        audience_cd="ADMIN",
        issue_category=req.issue_category,
    )
    log.info(
        "admin_chat_feedback",
        employee_no=admin.employee_no,
        message_id=req.message_id,
        rating=req.rating,
        issue=req.issue_category,
    )
    return {"received": True}
