"""AI 호출 기록 원문 정리 — 보관 기간(AI_CALL_TEXT_RETENTION_DAYS, 기본 30일)이 지난 원문 칸을 비운다.

- AI_LLM_CALL_LOG: 프롬프트·질문·다시 쓴 질의·응답·출력 JSON 을 NULL, TEXT_PURGED_AT 을 찍는다.
  행은 지우지 않는다(AI_CHATBOT_MESSAGE·AI_RAG_EVALUATION·AI_FDS_DECISION 이 LLM_CALL_ID 로 가리킴).
  토큰·비용·시간·상태·오류 종류·근거 조각 메타(우리 문서)는 남긴다.
- AI_AGENT_RUN.REQUEST_SUMMARY, AI_AGENT_STEP.INPUT/OUTPUT_SUMMARY 도 같은 기간 뒤 비운다(숫자는 그대로).
- 시스템 프롬프트 버전(AI_PROMPT_TEXT)은 우리가 쓴 지시문이라 남긴다.
- backfill_existing(): db/32 이전에 쌓인 행에 원문 저장 원칙을 소급 적용(회원 원문 비우기, 데모·관리자 원문 가리기).
  라이브에서는 사용자 OK 뒤 `python -m app.scripts.purge_ai_call_text --backfill` 로 한 번만.

정리는 정해진 코드(에이전트 도구 아님). lifespan 의 background task 로 6시간마다.
"""

from __future__ import annotations

import asyncio

import structlog

from ..config import settings

log = structlog.get_logger("ai_call_purge")

TICK_SEC = 6 * 3600
_TEXT_COLS = ("SYSTEM_PROMPT", "USER_PROMPT", "RAW_QUESTION", "REWRITTEN_QUERY", "RESPONSE_TEXT", "OUTPUT_JSON")

PURGE_CALLS_SQL = (
    'UPDATE public."AI_LLM_CALL_LOG" SET '
    + ", ".join(f'"{c}" = NULL' for c in _TEXT_COLS)
    + ', "TEXT_PURGED_AT" = now() '
    'WHERE "CALLED_AT" < now() - make_interval(days => $1) AND "TEXT_PURGED_AT" IS NULL AND ('
    + " OR ".join(f'"{c}" IS NOT NULL' for c in _TEXT_COLS) + ")"
)
PURGE_RUNS_SQL = (
    'UPDATE public."AI_AGENT_RUN" SET "REQUEST_SUMMARY" = NULL '
    'WHERE "STARTED_AT" < now() - make_interval(days => $1) AND "REQUEST_SUMMARY" IS NOT NULL'
)
PURGE_STEPS_SQL = (
    'UPDATE public."AI_AGENT_STEP" SET "INPUT_SUMMARY" = NULL, "OUTPUT_SUMMARY" = NULL '
    'WHERE "STARTED_AT" < now() - make_interval(days => $1) '
    'AND ("INPUT_SUMMARY" IS NOT NULL OR "OUTPUT_SUMMARY" IS NOT NULL)'
)


def _count(status: str) -> int:
    try:
        return int(str(status).split()[-1])
    except (ValueError, IndexError):
        return 0


async def purge_once(pool, days: int | None = None) -> dict:
    from ..agents.calllog import schema_v3
    from ..agents.tracing import trace_enabled

    days = int(days if days is not None else settings.AI_CALL_TEXT_RETENTION_DAYS)
    out = {"days": days, "calls": 0, "runs": 0, "steps": 0}
    async with pool.acquire() as conn:
        if schema_v3():
            out["calls"] = _count(await conn.execute(PURGE_CALLS_SQL, days))
        if trace_enabled():
            out["runs"] = _count(await conn.execute(PURGE_RUNS_SQL, days))
            out["steps"] = _count(await conn.execute(PURGE_STEPS_SQL, days))
    return out


async def run() -> None:
    """무한 루프 — lifespan 의 background task 로 시작."""
    from ..db import get_pool

    log.info("ai_call_purge_started", tick_sec=TICK_SEC, days=settings.AI_CALL_TEXT_RETENTION_DAYS)
    try:
        await asyncio.sleep(60)
        while True:
            try:
                stats = await purge_once(get_pool())
                if stats["calls"] or stats["runs"] or stats["steps"]:
                    log.info("ai_call_purge_tick", **stats)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("ai_call_purge_failed")
            await asyncio.sleep(TICK_SEC)
    except asyncio.CancelledError:
        log.info("ai_call_purge_stopped")
        raise


# ---------------------------------------------------------------------------
# db/32 이전 행 소급 정리 (한 번)
# ---------------------------------------------------------------------------

def owner_of_old_row(audience: str | None, created_by: str | None) -> str:
    """예전 챗봇 행의 내용 주인: ADMIN 화면 → admin, 데모 고객 번호 → demo, 나머지 → member."""
    from ..agents.user_models import DEMO_CUSTOMERS

    if (audience or "").upper() == "ADMIN":
        return "admin"
    cb = created_by or ""
    if cb.startswith("CUSTOMER:"):
        try:
            if int(cb.split(":", 1)[1]) in DEMO_CUSTOMERS:
                return "demo"
        except ValueError:
            pass
    return "member"


async def backfill_existing(pool, *, dry_run: bool = False) -> dict:
    """OWNER_TYPE 이 비어 있는(=db/32 이전) 호출 행과 회원·자동 작업 실행 요약에 원칙을 소급 적용."""
    from ..agents.calllog import masked, schema_v3

    out = {"calls_member_cleared": 0, "calls_masked": 0, "runs_cleared": 0, "steps_cleared": 0}
    async with pool.acquire() as conn:
        if schema_v3():
            rows = await conn.fetch(
                'SELECT "LLM_CALL_ID", "AUDIENCE_CD", "CREATED_BY", "USER_PROMPT", "RAW_QUESTION", '
                '"REWRITTEN_QUERY", "RESPONSE_TEXT" FROM public."AI_LLM_CALL_LOG" WHERE "OWNER_TYPE" IS NULL')
            for r in rows:
                owner = owner_of_old_row(r["AUDIENCE_CD"], r["CREATED_BY"])
                if owner == "member":
                    out["calls_member_cleared"] += 1
                    if not dry_run:
                        await conn.execute(
                            'UPDATE public."AI_LLM_CALL_LOG" SET "OWNER_TYPE" = \'member\', "RAW_TEXT_YN" = \'N\', '
                            + ", ".join(f'"{c}" = NULL' for c in _TEXT_COLS)
                            + ', "TEXT_PURGED_AT" = now() WHERE "LLM_CALL_ID" = $1', r["LLM_CALL_ID"])
                else:
                    out["calls_masked"] += 1
                    if not dry_run:
                        await conn.execute(
                            'UPDATE public."AI_LLM_CALL_LOG" SET "OWNER_TYPE" = $2, "RAW_TEXT_YN" = \'Y\', '
                            '"USER_PROMPT" = $3, "RAW_QUESTION" = $4, "REWRITTEN_QUERY" = $5, "RESPONSE_TEXT" = $6 '
                            'WHERE "LLM_CALL_ID" = $1',
                            r["LLM_CALL_ID"], owner, masked(r["USER_PROMPT"]), masked(r["RAW_QUESTION"]),
                            masked(r["REWRITTEN_QUERY"]), masked(r["RESPONSE_TEXT"]))
        # 실행 요약: 회원 채팅, 그 평가, 이상거래 설명(예전엔 실명이 프롬프트에 들어감), FAQ 초안(회원 질문)
        where = ('("USER_TYPE" = \'member\' OR ("ENTRY" = \'chat\' AND "USER_TYPE" IS NULL AND '
                 'coalesce("AUDIENCE_CD", \'USER\') = \'USER\') OR "ENTRY" IN (\'fds\', \'eval\', \'admin\'))')
        runs = f'SELECT "RUN_ID" FROM public."AI_AGENT_RUN" WHERE {where}'
        out["runs_cleared"] = int(await conn.fetchval(f"SELECT count(*) FROM ({runs}) x") or 0)
        out["steps_cleared"] = int(await conn.fetchval(
            f'SELECT count(*) FROM public."AI_AGENT_STEP" WHERE "RUN_ID" IN ({runs})') or 0)
        if not dry_run:
            await conn.execute(f'UPDATE public."AI_AGENT_RUN" SET "REQUEST_SUMMARY" = NULL WHERE {where}')
            await conn.execute('UPDATE public."AI_AGENT_STEP" SET "INPUT_SUMMARY" = NULL, "OUTPUT_SUMMARY" = NULL '
                               f'WHERE "RUN_ID" IN ({runs})')
    return out
