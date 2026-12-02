"""관리자 — 「AI 호출 기록」 라우터 (frontend-admin /ai-calls).

권한: require_admin(서버에서 막음, 고객·데모 API 에는 없음). 원문(프롬프트·질문·응답)은 ADMIN 만 —
감사(AUDIT) 계정은 숫자·구조·근거 메타만 본다. 열람은 admin_audit 가 감사 로그로 남긴다.

엔드포인트
- GET /api/admin/ai-calls               호출 목록 (기간·기능·내용 주인·모델·성공/실패·자동 작업·2순위 대체·실행 id)
- GET /api/admin/ai-calls/jobs?days=7   자동 작업(이상거래 설명·답변 평가·모델 시험 호출)별 처리·실패·비용 + 최근 실행
- GET /api/admin/ai-calls/{id}          호출 1건 상세 (보낸 것·받은 것·출처·결과, 같은 실행의 앞뒤 호출, 도구 단계)
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query

from ..errors import E_NOT_FOUND
from ..service import admin_ai_calls as svc
from ..service.admin_auth import CurrentAdmin, require_admin

router = APIRouter(prefix="/admin/ai-calls", tags=["admin-ai-calls"])


@router.get("")
async def list_calls_route(
    admin: CurrentAdmin = Depends(require_admin),
    days: int = Query(7, ge=1, le=90),
    agent_id: str | None = Query(None, max_length=40),
    owner_type: str | None = Query(None, pattern="^(admin|member|demo|system)$"),
    model: str | None = Query(None, max_length=80),
    status: str | None = Query(None, pattern="^(ok|error)$"),
    auto: bool | None = Query(None),
    fallback: bool | None = Query(None),
    run_id: str | None = Query(None, max_length=40),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    return await svc.list_calls(days=days, agent_id=agent_id, owner_type=owner_type, model=model, status=status,
                                auto=auto, fallback=fallback, run_id=run_id, limit=limit, offset=offset)


@router.get("/jobs")
async def jobs_route(
    admin: CurrentAdmin = Depends(require_admin),
    days: int = Query(7, ge=1, le=90),
) -> dict:
    return await svc.jobs(days)


@router.get("/{llm_call_id}")
async def get_call_route(
    llm_call_id: int,
    admin: CurrentAdmin = Depends(require_admin),
) -> dict:
    row = await svc.get_call(llm_call_id, can_view_raw=admin.auth_level_cd == "ADMIN")
    if row is None:
        raise HTTPException(status_code=404, detail={"code": E_NOT_FOUND, "message": "해당 AI 호출을 찾을 수 없습니다."})
    return row
