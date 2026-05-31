"""관리자 — FAQ 초안 큐 라우터 (KNOWLEDGE_GAP 피드백 → 사람 승인).

엔드포인트
- GET  /api/admin/faq-drafts/gap-candidates       KNOWLEDGE_GAP 👎 후보 질문 묶음
- POST /api/admin/faq-drafts                       후보(질문 묶음)로 LLM 초안 생성 + 큐 등록
- GET  /api/admin/faq-drafts                       초안 목록 (status 필터)
- GET  /api/admin/faq-drafts/{id}                  초안 단건
- POST /api/admin/faq-drafts/{id}/approve          승인 → AI_FAQ INSERT (별도 재색인 필요)
- POST /api/admin/faq-drafts/{id}/reject           반려

권한: require_admin.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..errors import E_EXTERNAL, E_NOT_FOUND
from ..service.admin_auth import CurrentAdmin, require_admin
from ..service.admin_faq_draft import (
    approve_draft,
    create_draft,
    get_draft,
    list_drafts,
    list_gap_candidates,
    reject_draft,
)

router = APIRouter(prefix="/admin/faq-drafts", tags=["admin-faq-drafts"])


@router.get("/gap-candidates")
async def list_gap_candidates_route(
    admin: CurrentAdmin = Depends(require_admin),
    audience_cd: str | None = Query(None, pattern="^(USER|ADMIN)$"),
    limit: int = Query(30, ge=1, le=200),
) -> dict:
    return await list_gap_candidates(audience_cd=audience_cd, limit=limit)


class GenerateRequest(BaseModel):
    audience_cd: str = Field(pattern="^(USER|ADMIN|BOTH)$")
    feedback_ids: list[int] = Field(default_factory=list)
    questions: list[str] = Field(min_length=1)


@router.post("")
async def create_draft_route(
    req: GenerateRequest,
    admin: CurrentAdmin = Depends(require_admin),
) -> dict:
    res = await create_draft(
        audience_cd=req.audience_cd,
        feedback_ids=req.feedback_ids,
        questions=req.questions,
        employee_no=admin.employee_no,
    )
    if res is None:
        raise HTTPException(
            status_code=503,
            detail={"code": E_EXTERNAL, "message": "초안 생성 실패 — LLM 응답 없음/형식 오류. 잠시 후 다시 시도해 주세요."},
        )
    return res


@router.get("")
async def list_drafts_route(
    admin: CurrentAdmin = Depends(require_admin),
    status_cd: str | None = Query(None, pattern="^(PENDING|APPROVED|REJECTED)$"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    return await list_drafts(status_cd=status_cd, limit=limit, offset=offset)


@router.get("/{draft_id}")
async def get_draft_route(
    draft_id: int,
    admin: CurrentAdmin = Depends(require_admin),
) -> dict:
    row = await get_draft(draft_id)
    if row is None:
        raise HTTPException(status_code=404, detail={"code": E_NOT_FOUND, "message": "초안을 찾을 수 없습니다."})
    return row


class ApproveRequest(BaseModel):
    category: str | None = None
    question: str | None = None
    answer: str | None = None
    audience_cd: str | None = Field(default=None, pattern="^(USER|ADMIN|BOTH)$")


@router.post("/{draft_id}/approve")
async def approve_draft_route(
    draft_id: int,
    req: ApproveRequest,
    admin: CurrentAdmin = Depends(require_admin),
) -> dict:
    res = await approve_draft(
        draft_id,
        admin.employee_no,
        category=req.category,
        question=req.question,
        answer=req.answer,
        audience_cd=req.audience_cd,
    )
    if res is None:
        raise HTTPException(status_code=404, detail={"code": E_NOT_FOUND, "message": "초안을 찾을 수 없습니다."})
    return res


class RejectRequest(BaseModel):
    note: str | None = None


@router.post("/{draft_id}/reject")
async def reject_draft_route(
    draft_id: int,
    req: RejectRequest,
    admin: CurrentAdmin = Depends(require_admin),
) -> dict:
    res = await reject_draft(draft_id, admin.employee_no, note=req.note)
    if res is None:
        raise HTTPException(status_code=404, detail={"code": E_NOT_FOUND, "message": "초안을 찾을 수 없습니다."})
    return res
