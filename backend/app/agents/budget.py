"""공개 데모 하루 LLM 비용 상한 (AI_DAILY_BUDGET_USD).

- 오늘(KST, DB 시간대) 쓴 금액 = AI_AGENT_STEP(kind=llm).COST_USD 합계 + 아직 저장 전인 이 서버의 호출분.
  DB 합계는 30초 동안 기억해 요청마다 집계 쿼리를 돌리지 않는다.
- 상한에 닿으면 LLM 을 부르지 않는다(BudgetReached). 챗봇은 안내 문구로, 답변 평가는 건너뛰고,
  이상거래 설명은 규칙 설명으로, FAQ 초안은 실패로 끝난다.
- 결정(2026-12-02): 라이브의 고객·관리자 챗봇과 백그라운드 호출 전부를 하나의 상한으로 묶는다(로그인 정보가 공개된 데모라).
- 상한이 비어 있으면(None·0) 검사하지 않는다.
"""

from __future__ import annotations

import time
from datetime import date
from decimal import Decimal

import structlog

from ..config import settings

log = structlog.get_logger("agents.budget")

_CACHE_SEC = 30.0
_state = {"day": None, "db_spent": Decimal("0"), "db_at": 0.0, "pending": Decimal("0")}


class BudgetReached(RuntimeError):
    """오늘 비용 상한에 닿아 LLM 을 부르지 않음."""


def limit_usd() -> Decimal | None:
    v = settings.AI_DAILY_BUDGET_USD
    return Decimal(str(v)) if v else None


def _roll_day() -> None:
    today = date.today()
    if _state["day"] != today:
        _state.update(day=today, db_spent=Decimal("0"), db_at=0.0, pending=Decimal("0"))


def add_spent(usd: Decimal) -> None:
    """LLM 호출 직후(콜백) 더한다 — 실행 기록이 저장되기 전에도 상한이 바로 반영되게."""
    _roll_day()
    _state["pending"] += usd


async def spent_today(pool=None) -> Decimal:
    _roll_day()
    if pool is not None and time.monotonic() - _state["db_at"] > _CACHE_SEC:
        try:
            from .tracing import schema_v2, trace_enabled

            if trace_enabled() and schema_v2():
                async with pool.acquire() as conn:
                    v = await conn.fetchval(
                        'SELECT COALESCE(sum("COST_USD"), 0) FROM public."AI_AGENT_STEP" '
                        "WHERE \"KIND\" = 'llm' AND \"STARTED_AT\" >= date_trunc('day', now())")
                # DB 합계에는 이미 저장된 호출이 들어 있으므로, 저장 전 몫만 남긴다(대략: 새로 읽을 때 비움)
                _state.update(db_spent=Decimal(str(v or 0)), db_at=time.monotonic(), pending=Decimal("0"))
        except Exception:
            log.exception("ai_budget_read_failed")
    return _state["db_spent"] + _state["pending"]


async def check(pool=None) -> None:
    lim = limit_usd()
    if lim is None:
        return
    spent = await spent_today(pool)
    if spent >= lim:
        log.warning("ai_daily_budget_reached", spent_usd=str(spent), limit_usd=str(lim))
        raise BudgetReached(f"오늘 AI 사용 한도(${lim})에 닿음")


async def status(pool) -> dict:
    lim = limit_usd()
    spent = await spent_today(pool)
    return {"limit_usd": float(lim) if lim is not None else None, "spent_usd": float(spent),
            "reached": bool(lim is not None and spent >= lim)}


def reset_for_test(spent: Decimal | float = 0) -> None:
    _state.update(day=date.today(), db_spent=Decimal(str(spent)), db_at=time.monotonic() + 10**9,
                  pending=Decimal("0"))
