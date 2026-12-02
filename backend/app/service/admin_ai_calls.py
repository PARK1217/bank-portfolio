"""관리자 — 「AI 호출 기록」 조회 (AI_LLM_CALL_LOG + AI_PROMPT_TEXT + AI_AGENT_RUN/STEP). 읽기 전용.

- 목록: 기간·기능(agent)·내용 주인·모델·성공/실패·자동 작업·2순위 대체·실행 id 로 거르기, 최근 순.
- 상세: 언제·누가 / 보낸 것(시스템 프롬프트 버전·사용자 프롬프트·근거·설정) / 받은 것(원문·JSON) / 출처 / 결과.
  원문은 RAW_TEXT_YN='Y'(데모·관리자·자동 작업) 행에만 있고, 보관 기간(30일)이 지나면 비워진다.
  감사(AUDIT) 계정에는 원문을 주지 않는다(can_view_raw=False) — 숫자·구조·근거 메타만.
- 자동 작업: 이상거래 설명·답변 평가(이벤트마다 도는 AI)와 모델 시험 호출의 처리 건수·실패 원인·비용, 최근 실행.

db/32 가 없으면 enabled=False 와 빈 결과(화면이 안내).
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal

from ..agents import calllog, tracing
from ..db import get_pool

AUTO_AGENTS = ("fds_explain_agent", "answer_eval_agent", "model_check")
JOBS = (
    {"key": "fds_explain_agent", "name": "이상거래 설명", "entry": "fds",
     "trigger": "이체 이벤트(Kafka) 점수 60 이상일 때마다"},
    {"key": "answer_eval_agent", "name": "답변 평가", "entry": "eval",
     "trigger": "챗봇이 LLM 으로 답할 때마다(지표 4개)"},
    {"key": "model_check", "name": "모델 시험 호출", "entry": None,
     "trigger": "관리자 AI 모델 화면을 열 때(모델마다 10분에 1번)"},
)

_LIST_COLS = (
    'c."LLM_CALL_ID", c."CALLED_AT", c."AGENT_ID", c."PURPOSE_CD", c."OWNER_TYPE", c."PROVIDER", c."MODEL_NAME", '
    'c."MODEL_RANK", c."PROMPT_TOKENS", c."COMPLETION_TOKENS", c."CACHE_READ_TOKENS", c."COST_USD", c."LATENCY_MS", '
    'c."STATUS_CD", c."ERROR_KIND", c."CACHE_HIT_YN", c."RUN_ID", c."RAW_TEXT_YN", c."TRUNCATED_YN", '
    'c."TEXT_PURGED_AT", r."ENTRY", r."USER_TYPE"'
)


def _num(v):
    return float(v) if isinstance(v, Decimal) else v


def _json(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


def _item(r) -> dict:
    rank = r["MODEL_RANK"]
    return {
        "llm_call_id": int(r["LLM_CALL_ID"]),
        "called_at": r["CALLED_AT"],
        "agent_id": r["AGENT_ID"],
        "purpose_cd": r["PURPOSE_CD"],
        "owner_type": r["OWNER_TYPE"],
        "provider": r["PROVIDER"],
        "model": r["MODEL_NAME"],
        "model_rank": rank,
        "fallback": bool(rank and rank > 1 and r["STATUS_CD"] == "OK"),
        "input_tokens": r["PROMPT_TOKENS"],
        "output_tokens": r["COMPLETION_TOKENS"],
        "cache_read_tokens": r["CACHE_READ_TOKENS"],
        "cost_usd": _num(r["COST_USD"]),
        "latency_ms": r["LATENCY_MS"],
        "status": r["STATUS_CD"],
        "error_kind": r["ERROR_KIND"],
        "cache_hit": r["CACHE_HIT_YN"] == "Y",
        "run_id": str(r["RUN_ID"]) if r["RUN_ID"] else None,
        "entry": r["ENTRY"],
        "user_type": r["USER_TYPE"],
        "raw_text": r["RAW_TEXT_YN"] == "Y",
        "truncated": r["TRUNCATED_YN"] == "Y",
        "text_purged": r["TEXT_PURGED_AT"] is not None,
        "auto": (r["AGENT_ID"] or "") in AUTO_AGENTS,
    }


async def _fx(pool) -> dict | None:
    from .fx_rate import usd_krw

    try:
        return await usd_krw(pool)
    except Exception:
        return None


async def list_calls(*, days: int = 7, agent_id: str | None = None, owner_type: str | None = None,
                     model: str | None = None, status: str | None = None, auto: bool | None = None,
                     fallback: bool | None = None, run_id: str | None = None,
                     limit: int = 50, offset: int = 0) -> dict:
    if not calllog.schema_v3():
        return {"enabled": False, "items": [], "total": 0, "fx": None, "facets": {"agents": [], "models": []}}
    where: list[str] = []
    args: list = []

    def add(cond: str, val) -> None:
        args.append(val)
        where.append(cond.replace("?", f"${len(args)}"))

    if run_id:  # 실행 id 로 볼 때는 기간과 상관없이
        try:
            rid = uuid.UUID(run_id)
        except ValueError:
            return {"enabled": True, "items": [], "total": 0, "fx": None, "facets": {"agents": [], "models": []}}
        add('c."RUN_ID" = ?', rid)
    else:
        add('c."CALLED_AT" >= now() - make_interval(days => ?::int)', int(days))
    if agent_id:
        add('c."AGENT_ID" = ?', agent_id)
    if owner_type:
        add('c."OWNER_TYPE" = ?', owner_type)
    if model:
        add('c."MODEL_NAME" = ?', model)
    if status == "ok":
        where.append('c."STATUS_CD" = \'OK\'')
    elif status == "error":
        where.append('c."STATUS_CD" <> \'OK\'')
    if auto is True:
        add('c."AGENT_ID" = ANY(?::text[])', list(AUTO_AGENTS))
    elif auto is False:
        add('NOT (coalesce(c."AGENT_ID", \'\') = ANY(?::text[]))', list(AUTO_AGENTS))
    if fallback:
        where.append('c."MODEL_RANK" > 1 AND c."STATUS_CD" = \'OK\'')
    where_sql = " AND ".join(where)
    frm = 'FROM public."AI_LLM_CALL_LOG" c LEFT JOIN public."AI_AGENT_RUN" r ON r."RUN_ID" = c."RUN_ID"'
    pool = get_pool()
    async with pool.acquire() as conn:
        total = await conn.fetchval(f"SELECT count(*) {frm} WHERE {where_sql}", *args)
        rows = await conn.fetch(
            f"SELECT {_LIST_COLS} {frm} WHERE {where_sql} "
            f'ORDER BY c."CALLED_AT" DESC, c."LLM_CALL_ID" DESC LIMIT {int(limit)} OFFSET {int(offset)}', *args)
        agents = await conn.fetch(
            'SELECT DISTINCT "AGENT_ID" FROM public."AI_LLM_CALL_LOG" '
            'WHERE "AGENT_ID" IS NOT NULL AND "CALLED_AT" >= now() - interval \'90 days\' ORDER BY 1')
        models = await conn.fetch(
            'SELECT DISTINCT "MODEL_NAME" FROM public."AI_LLM_CALL_LOG" '
            'WHERE "MODEL_NAME" IS NOT NULL AND "CALLED_AT" >= now() - interval \'90 days\' ORDER BY 1')
    return {
        "enabled": True,
        "items": [_item(r) for r in rows],
        "total": int(total or 0),
        "fx": await _fx(pool),
        "facets": {"agents": [a["AGENT_ID"] for a in agents], "models": [m["MODEL_NAME"] for m in models]},
    }


async def get_call(llm_call_id: int, *, can_view_raw: bool) -> dict | None:
    if not calllog.schema_v3():
        return None
    pool = get_pool()
    async with pool.acquire() as conn:
        r = await conn.fetchrow(
            f'SELECT {_LIST_COLS}, c."TRACE_ID", c."AUDIENCE_CD", c."SETTINGS", c."SYSTEM_HASH", c."SYSTEM_PROMPT", '
            'c."USER_PROMPT", c."RAW_QUESTION", c."REWRITTEN_QUERY", c."RETRIEVED_CONTEXT", c."RESPONSE_TEXT", '
            'c."OUTPUT_JSON", c."TOOL_CALLS", c."TEXT_SHAPE", c."ERROR_MESSAGE", c."CACHE_WRITE_TOKENS", '
            'c."STEP_ID", r."ROUTE", r."OUTCOME", r."STATUS" AS run_status, r."STARTED_AT" AS run_started, '
            'r."PARENT_RUN_ID", r."AUDIENCE_CD" AS run_audience, '
            'p."TEXT" AS system_text, p."FIRST_SEEN", p."LAST_SEEN" '
            'FROM public."AI_LLM_CALL_LOG" c '
            'LEFT JOIN public."AI_AGENT_RUN" r ON r."RUN_ID" = c."RUN_ID" '
            'LEFT JOIN public."AI_PROMPT_TEXT" p ON p."HASH" = c."SYSTEM_HASH" '
            'WHERE c."LLM_CALL_ID" = $1', llm_call_id)
        if r is None:
            return None
        siblings, tools = [], []
        if r["RUN_ID"]:
            sib = await conn.fetch(
                'SELECT "LLM_CALL_ID", "CALLED_AT", "AGENT_ID", "PROVIDER", "MODEL_NAME", "MODEL_RANK", '
                '"STATUS_CD", "ERROR_KIND", "LATENCY_MS", "CACHE_HIT_YN" FROM public."AI_LLM_CALL_LOG" '
                'WHERE "RUN_ID" = $1 ORDER BY "CALLED_AT", "LLM_CALL_ID"', r["RUN_ID"])
            siblings = [{"llm_call_id": int(s["LLM_CALL_ID"]), "called_at": s["CALLED_AT"], "agent_id": s["AGENT_ID"],
                         "provider": s["PROVIDER"], "model": s["MODEL_NAME"], "model_rank": s["MODEL_RANK"],
                         "status": s["STATUS_CD"], "error_kind": s["ERROR_KIND"], "latency_ms": s["LATENCY_MS"],
                         "cache_hit": s["CACHE_HIT_YN"] == "Y"} for s in sib]
            if tracing.trace_enabled():
                ts = await conn.fetch(
                    'SELECT "NAME", "AGENT_ID", "INPUT_SUMMARY", "OUTPUT_SUMMARY", "LATENCY_MS", "ERROR" '
                    'FROM public."AI_AGENT_STEP" WHERE "RUN_ID" = $1 AND "KIND" = \'tool\' ORDER BY "SEQ"', r["RUN_ID"])
                tools = [{"name": t["NAME"], "agent_id": t["AGENT_ID"], "input": t["INPUT_SUMMARY"],
                          "output": t["OUTPUT_SUMMARY"], "latency_ms": t["LATENCY_MS"], "error": t["ERROR"]} for t in ts]
        ev = await conn.fetchrow(
            'SELECT "FAITHFULNESS", "ANSWER_RELEVANCY", "CONTEXT_PRECISION", "CONTEXT_RECALL", "EVALUATED_AT" '
            'FROM public."AI_RAG_EVALUATION" WHERE "LLM_CALL_ID" = $1 AND "DELETE_YN" = \'N\' '
            'ORDER BY "EVAL_ID" DESC LIMIT 1', llm_call_id)
        prompt_uses = None
        if r["SYSTEM_HASH"]:
            prompt_uses = await conn.fetchval(
                'SELECT count(*) FROM public."AI_LLM_CALL_LOG" WHERE "SYSTEM_HASH" = $1', r["SYSTEM_HASH"])
    raw = can_view_raw and r["RAW_TEXT_YN"] == "Y"
    out = _item(r)
    out.update({
        "trace_id": r["TRACE_ID"],
        "audience_cd": r["AUDIENCE_CD"] or r["run_audience"],
        "settings": _json(r["SETTINGS"]),
        "system_prompt": {
            "hash": r["SYSTEM_HASH"], "text": r["system_text"] or r["SYSTEM_PROMPT"],
            "first_seen": r["FIRST_SEEN"], "last_seen": r["LAST_SEEN"], "uses": int(prompt_uses or 0),
        } if (r["SYSTEM_HASH"] or r["SYSTEM_PROMPT"]) else None,
        "user_prompt": r["USER_PROMPT"] if raw else None,
        "raw_question": r["RAW_QUESTION"] if raw else None,
        "rewritten_query": r["REWRITTEN_QUERY"] if raw else None,
        "response_text": r["RESPONSE_TEXT"] if raw else None,
        "output_json": _json(r["OUTPUT_JSON"]) if raw else None,
        "tool_calls": _json(r["TOOL_CALLS"]),
        "text_shape": _json(r["TEXT_SHAPE"]),
        "retrieved_context": _json(r["RETRIEVED_CONTEXT"]),
        "error_message": r["ERROR_MESSAGE"],
        "cache_write_tokens": r["CACHE_WRITE_TOKENS"],
        "step_id": str(r["STEP_ID"]) if r["STEP_ID"] else None,
        "run": {"run_id": str(r["RUN_ID"]), "entry": r["ENTRY"], "route": r["ROUTE"], "outcome": r["OUTCOME"],
                "status": r["run_status"], "user_type": r["USER_TYPE"], "started_at": r["run_started"],
                "parent_run_id": str(r["PARENT_RUN_ID"]) if r["PARENT_RUN_ID"] else None} if r["RUN_ID"] else None,
        "siblings": siblings,
        "tools": tools,
        "evaluation": {k.lower(): _num(ev[k]) for k in ("FAITHFULNESS", "ANSWER_RELEVANCY", "CONTEXT_PRECISION",
                                                       "CONTEXT_RECALL")} | {"evaluated_at": ev["EVALUATED_AT"]}
        if ev else None,
        # 원문이 없는 이유 — 화면 안내용
        "raw_reason": None if raw else (
            "purged" if r["TEXT_PURGED_AT"] is not None and r["RAW_TEXT_YN"] == "Y" else
            "member" if r["RAW_TEXT_YN"] == "N" else
            "no_permission" if not can_view_raw else "none"),
        "raw_hidden": not can_view_raw,
        "fx": await _fx(pool),
    })
    return out


async def jobs(days: int = 7) -> dict:
    """자동 작업별 처리 건수·성공·대체·실패·실패 원인·비용 + 최근 실행 20건."""
    if not calllog.schema_v3():
        return {"enabled": False, "jobs": [], "fx": None}
    pool = get_pool()
    out = []
    async with pool.acquire() as conn:
        for job in JOBS:
            calls = await conn.fetchrow(
                'SELECT count(*) AS n, count(*) FILTER (WHERE "STATUS_CD" = \'OK\') AS ok, '
                'count(*) FILTER (WHERE "STATUS_CD" = \'OK\' AND "MODEL_RANK" > 1) AS fallback, '
                'sum("COST_USD") AS cost, sum("PROMPT_TOKENS") AS tin, sum("COMPLETION_TOKENS") AS tout '
                'FROM public."AI_LLM_CALL_LOG" WHERE "AGENT_ID" = $1 AND "CALLED_AT" >= now() - make_interval(days => $2)',
                job["key"], days)
            errors = await conn.fetch(
                'SELECT coalesce("ERROR_KIND", \'error\') AS kind, count(*) AS n FROM public."AI_LLM_CALL_LOG" '
                'WHERE "AGENT_ID" = $1 AND "STATUS_CD" <> \'OK\' AND "CALLED_AT" >= now() - make_interval(days => $2) '
                'GROUP BY 1 ORDER BY 2 DESC LIMIT 5', job["key"], days)
            item = {**job, "calls": int(calls["n"] or 0), "calls_ok": int(calls["ok"] or 0),
                    "calls_fallback": int(calls["fallback"] or 0), "cost_usd": _num(calls["cost"]),
                    "input_tokens": int(calls["tin"] or 0), "output_tokens": int(calls["tout"] or 0),
                    "error_kinds": [{"kind": e["kind"], "count": int(e["n"])} for e in errors],
                    "runs": None, "recent": []}
            if job["entry"] and tracing.trace_enabled():
                rs = await conn.fetchrow(
                    'SELECT count(*) AS n, count(*) FILTER (WHERE "STATUS" = \'ok\') AS ok, '
                    'count(*) FILTER (WHERE "STATUS" = \'error\') AS failed FROM public."AI_AGENT_RUN" '
                    'WHERE "ENTRY" = $1 AND "STARTED_AT" >= now() - make_interval(days => $2)', job["entry"], days)
                outcomes = await conn.fetch(
                    'SELECT "OUTCOME", count(*) AS n FROM public."AI_AGENT_RUN" WHERE "ENTRY" = $1 '
                    'AND "STARTED_AT" >= now() - make_interval(days => $2) GROUP BY 1 ORDER BY 2 DESC', job["entry"], days)
                item["runs"] = {"total": int(rs["n"] or 0), "ok": int(rs["ok"] or 0), "failed": int(rs["failed"] or 0),
                                "outcomes": [{"outcome": o["OUTCOME"], "count": int(o["n"])} for o in outcomes]}
                recent = await conn.fetch(
                    'SELECT r."RUN_ID", r."STARTED_AT", r."FINISHED_AT", r."STATUS", r."OUTCOME", r."ERROR", '
                    'p."STARTED_AT" AS event_at, '
                    '(SELECT count(*) FROM public."AI_LLM_CALL_LOG" c WHERE c."RUN_ID" = r."RUN_ID") AS calls, '
                    '(SELECT count(*) FROM public."AI_LLM_CALL_LOG" c WHERE c."RUN_ID" = r."RUN_ID" '
                    '   AND c."STATUS_CD" <> \'OK\') AS failed_calls, '
                    '(SELECT sum(c."COST_USD") FROM public."AI_LLM_CALL_LOG" c WHERE c."RUN_ID" = r."RUN_ID") AS cost '
                    'FROM public."AI_AGENT_RUN" r LEFT JOIN public."AI_AGENT_RUN" p ON p."RUN_ID" = r."PARENT_RUN_ID" '
                    'WHERE r."ENTRY" = $1 ORDER BY r."STARTED_AT" DESC LIMIT 20', job["entry"])
                item["recent"] = [{
                    "run_id": str(x["RUN_ID"]), "started_at": x["STARTED_AT"], "finished_at": x["FINISHED_AT"],
                    "event_at": x["event_at"], "status": x["STATUS"], "outcome": x["OUTCOME"],
                    "error": x["ERROR"], "calls": int(x["calls"] or 0), "failed_calls": int(x["failed_calls"] or 0),
                    "cost_usd": _num(x["cost"]),
                    "duration_ms": int((x["FINISHED_AT"] - x["STARTED_AT"]).total_seconds() * 1000)
                    if x["FINISHED_AT"] and x["STARTED_AT"] else None,
                } for x in recent]
            elif not job["entry"]:
                recent = await conn.fetch(
                    'SELECT "LLM_CALL_ID", "CALLED_AT", "PROVIDER", "MODEL_NAME", "STATUS_CD", "ERROR_KIND", "LATENCY_MS" '
                    'FROM public."AI_LLM_CALL_LOG" WHERE "AGENT_ID" = $1 ORDER BY "CALLED_AT" DESC LIMIT 20', job["key"])
                item["recent_calls"] = [{
                    "llm_call_id": int(x["LLM_CALL_ID"]), "called_at": x["CALLED_AT"], "provider": x["PROVIDER"],
                    "model": x["MODEL_NAME"], "status": x["STATUS_CD"], "error_kind": x["ERROR_KIND"],
                    "latency_ms": x["LATENCY_MS"]} for x in recent]
            out.append(item)
    return {"enabled": True, "days": days, "jobs": out, "fx": await _fx(pool)}
