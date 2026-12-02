"""관리자 — 에이전트 실행 흐름 라우터 (frontend-admin /observability "실행 흐름" 카드).

권한: 감사 로그(/api/admin/audit/*)와 같은 require_admin — 실행 기록에 다른 사용자의 질문 요약이 보이기 때문.

엔드포인트
- GET /api/admin/agent-runs                요청 목록 (최근 순, 경로·상태·결과·토큰·비용)
- GET /api/admin/agent-runs/usage?days=1|7|30   에이전트별·모델별 토큰·비용 합계
- GET /api/admin/agent-runs/costs               오늘·이번 달 비용(달러), 모델·기능·사용자 구분별, 상한 대비, 환율
- GET /api/admin/agent-runs/graph[?run_id=]     그래프 mermaid (run_id 가 있으면 지나간 노드 강조)
- GET /api/admin/agent-runs/{run_id}       실행 1건 + 단계 + 이어진 실행(답변 평가) + 연결된 LLM 호출 id
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query

from ..errors import E_NOT_FOUND
from ..service import agent_runs as svc
from ..service.admin_auth import CurrentAdmin, require_admin

router = APIRouter(prefix="/admin/agent-runs", tags=["admin-agent-runs"])


@router.get("")
async def list_runs_route(
    admin: CurrentAdmin = Depends(require_admin),
    entry: str | None = Query(None, pattern="^(chat|fds|admin|eval)$"),
    route: str | None = Query(None, max_length=40),
    status: str | None = Query(None, pattern="^(running|ok|handoff|refused|error)$"),
    q: str | None = Query(None, max_length=100),
    days: int = Query(7, ge=1, le=90),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    return await svc.list_runs(entry=entry, route=route, status=status, q=q, days=days, limit=limit, offset=offset)


@router.get("/usage")
async def usage_route(
    admin: CurrentAdmin = Depends(require_admin),
    days: int = Query(7, ge=1, le=90),
) -> dict:
    return await svc.usage(days)


@router.get("/costs")
async def costs_route(admin: CurrentAdmin = Depends(require_admin)) -> dict:
    """비용 화면 — 오늘·이번 달 합계(달러·원), 모델별·기능별·사용자 구분별, 데모 하루 상한 대비, ECOS 환율 기준일."""
    return await svc.costs()


@router.get("/graph")
async def graph_route(
    admin: CurrentAdmin = Depends(require_admin),
    run_id: str | None = Query(None, max_length=40),
) -> dict:
    visited: list[str] = []
    if run_id:
        run = await svc.get_run(run_id)
        if run is not None and run["entry"] == "chat":
            visited = svc.visited_nodes(run)
    return {"mermaid": svc.graph_mermaid(visited), "visited": visited}


@router.get("/{run_id}")
async def get_run_route(
    run_id: str,
    admin: CurrentAdmin = Depends(require_admin),
) -> dict:
    run = await svc.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail={"code": E_NOT_FOUND, "message": "해당 실행 기록을 찾을 수 없습니다."})
    return run
