"""관리자 — 에이전트 실행 기록 조회 (AI_AGENT_RUN / AI_AGENT_STEP). 읽기 전용.

실행 기록 테이블(db/30_agent_trace.sql)이 없으면 빈 결과와 trace_enabled=False 를 돌려준다.
비용은 달러(COST_USD, db/31)로 저장돼 있고 화면이 ECOS 환율로 원을 함께 보여 준다.
단가가 없는 모델은 NULL → 화면 "단가 없음"(0원으로 숨기지 않음). db/31 전 행은 COST_KRW(대개 NULL)만 있다.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from ..agents import tracing
from ..db import get_pool

_RUN_COLS_BASE = (
    '"RUN_ID", "PARENT_RUN_ID", "STARTED_AT", "FINISHED_AT", "ENTRY", "USER_REF", "AUDIENCE_CD", '
    '"SESSION_ID", "REQUEST_SUMMARY", "ROUTE", "STATUS", "OUTCOME", '
    '"TOTAL_INPUT_TOKENS", "TOTAL_OUTPUT_TOKENS", "TOTAL_COST_KRW", "ERROR"'
)


def _run_cols() -> str:
    return _RUN_COLS_BASE + (', "TOTAL_COST_USD", "USER_TYPE", "REQUESTED_MODEL"' if tracing.schema_v2() else "")


def _g(r, key):
    try:
        return r[key]
    except KeyError:
        return None


def _num(v):
    return float(v) if isinstance(v, Decimal) else v


def _run(r) -> dict:
    started, finished = r["STARTED_AT"], r["FINISHED_AT"]
    return {
        "run_id": str(r["RUN_ID"]),
        "parent_run_id": str(r["PARENT_RUN_ID"]) if r["PARENT_RUN_ID"] else None,
        "started_at": started,
        "finished_at": finished,
        "duration_ms": int((finished - started).total_seconds() * 1000) if started and finished else None,
        "entry": r["ENTRY"],
        "user_ref": r["USER_REF"],
        "audience_cd": r["AUDIENCE_CD"],
        "session_id": r["SESSION_ID"],
        "request_summary": r["REQUEST_SUMMARY"],
        "route": r["ROUTE"],
        "status": r["STATUS"],
        "outcome": r["OUTCOME"],
        "input_tokens": r["TOTAL_INPUT_TOKENS"],
        "output_tokens": r["TOTAL_OUTPUT_TOKENS"],
        "cost_krw": _num(r["TOTAL_COST_KRW"]),
        "cost_usd": _num(_g(r, "TOTAL_COST_USD")),
        "user_type": _g(r, "USER_TYPE"),
        "requested_model": _g(r, "REQUESTED_MODEL"),
        "error": r["ERROR"],
    }


def _step(r) -> dict:
    return {
        "step_id": str(r["STEP_ID"]),
        "parent_step_id": str(r["PARENT_STEP_ID"]) if r["PARENT_STEP_ID"] else None,
        "seq": r["SEQ"],
        "kind": r["KIND"],
        "name": r["NAME"],
        "agent_id": r["AGENT_ID"],
        "provider": r["PROVIDER"],
        "model": r["MODEL"],
        "input_summary": r["INPUT_SUMMARY"],
        "output_summary": r["OUTPUT_SUMMARY"],
        "input_tokens": r["INPUT_TOKENS"],
        "output_tokens": r["OUTPUT_TOKENS"],
        "cost_krw": _num(r["COST_KRW"]),
        "cost_usd": _num(_g(r, "COST_USD")),
        "latency_ms": r["LATENCY_MS"],
        "started_at": r["STARTED_AT"],
        "error": r["ERROR"],
    }


async def list_runs(*, entry: str | None, route: str | None, status: str | None, q: str | None,
                    days: int, limit: int, offset: int) -> dict:
    if not tracing.trace_enabled():
        return {"items": [], "total": 0, "trace_enabled": False}
    where = ['"STARTED_AT" >= now() - make_interval(days => $1)']
    args: list = [int(days)]
    for col, val in (("ENTRY", entry), ("ROUTE", route), ("STATUS", status)):
        if val:
            args.append(val)
            where.append(f'"{col}" = ${len(args)}')
    if q:
        args.append(f"%{q}%")
        where.append(f'"REQUEST_SUMMARY" ILIKE ${len(args)}')
    w = " AND ".join(where)
    async with get_pool().acquire() as conn:
        total = await conn.fetchval(f'SELECT count(*) FROM public."AI_AGENT_RUN" WHERE {w}', *args)
        rows = await conn.fetch(
            f'SELECT {_run_cols()} FROM public."AI_AGENT_RUN" WHERE {w} '
            f'ORDER BY "STARTED_AT" DESC LIMIT {int(limit)} OFFSET {int(offset)}', *args)
    return {"items": [_run(r) for r in rows], "total": int(total or 0), "trace_enabled": True}


async def _steps(conn, run_id: uuid.UUID) -> list[dict]:
    rows = await conn.fetch(
        'SELECT "STEP_ID", "PARENT_STEP_ID", "SEQ", "KIND", "NAME", "AGENT_ID", "PROVIDER", "MODEL", '
        '"INPUT_SUMMARY", "OUTPUT_SUMMARY", "INPUT_TOKENS", "OUTPUT_TOKENS", "COST_KRW", "LATENCY_MS", '
        '"STARTED_AT", "ERROR"' + (', "COST_USD"' if tracing.schema_v2() else "")
        + ' FROM public."AI_AGENT_STEP" WHERE "RUN_ID" = $1 ORDER BY "SEQ"', run_id)
    return [_step(r) for r in rows]


async def get_run(run_id: str) -> dict | None:
    if not tracing.trace_enabled():
        return None
    try:
        rid = uuid.UUID(run_id)
    except ValueError:
        return None
    async with get_pool().acquire() as conn:
        r = await conn.fetchrow(f'SELECT {_run_cols()} FROM public."AI_AGENT_RUN" WHERE "RUN_ID" = $1', rid)
        if r is None:
            return None
        out = _run(r)
        out["steps"] = await _steps(conn, rid)
        children = await conn.fetch(
            f'SELECT {_run_cols()} FROM public."AI_AGENT_RUN" WHERE "PARENT_RUN_ID" = $1 ORDER BY "STARTED_AT"', rid)
        out["children"] = []
        for c in children:
            cd = _run(c)
            cd["steps"] = await _steps(conn, c["RUN_ID"])
            out["children"].append(cd)
        llm = await conn.fetch(
            'SELECT "LLM_CALL_ID" FROM public."AI_LLM_CALL_LOG" WHERE "RUN_ID" = $1 ORDER BY "LLM_CALL_ID"', rid)
        out["llm_call_ids"] = [int(x["LLM_CALL_ID"]) for x in llm]
    return out


def _cost_col() -> str:
    return '"COST_USD"' if tracing.schema_v2() else 'NULL::numeric'


async def usage(days: int) -> dict:
    """에이전트별·모델별 LLM 토큰·비용(달러) 합계. cost_unknown_calls = 단가가 없어 비용이 NULL 인 호출 수."""
    if not tracing.trace_enabled():
        return {"days": days, "items": [], "totals": None, "trace_enabled": False}
    c = _cost_col()
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            'SELECT "AGENT_ID", "PROVIDER", "MODEL", count(*) AS calls, '
            '  count(*) FILTER (WHERE "ERROR" IS NOT NULL) AS failed, '
            '  COALESCE(sum("INPUT_TOKENS"), 0) AS in_tok, COALESCE(sum("OUTPUT_TOKENS"), 0) AS out_tok, '
            f'  sum({c}) AS cost, '
            f'  count(*) FILTER (WHERE {c} IS NULL AND "ERROR" IS NULL) AS cost_unknown '
            'FROM public."AI_AGENT_STEP" '
            'WHERE "KIND" = \'llm\' AND "STARTED_AT" >= now() - make_interval(days => $1) '
            'GROUP BY "AGENT_ID", "PROVIDER", "MODEL" '
            'ORDER BY COALESCE(sum("INPUT_TOKENS"), 0) + COALESCE(sum("OUTPUT_TOKENS"), 0) DESC',
            int(days))
        runs = await conn.fetchrow(
            'SELECT count(*) AS n, COALESCE(sum("TOTAL_INPUT_TOKENS"),0) AS in_tok, '
            'COALESCE(sum("TOTAL_OUTPUT_TOKENS"),0) AS out_tok '
            'FROM public."AI_AGENT_RUN" WHERE "STARTED_AT" >= now() - make_interval(days => $1)', int(days))
    items = [{
        "agent_id": r["AGENT_ID"], "provider": r["PROVIDER"], "model": r["MODEL"], "calls": r["calls"],
        "failed": r["failed"], "input_tokens": int(r["in_tok"]), "output_tokens": int(r["out_tok"]),
        "cost_usd": _num(r["cost"]), "cost_unknown_calls": r["cost_unknown"],
    } for r in rows]
    return {"days": days, "items": items, "trace_enabled": True,
            "totals": {"runs": runs["n"], "input_tokens": int(runs["in_tok"]), "output_tokens": int(runs["out_tok"]),
                       "cost_usd": _num(sum((Decimal(str(i["cost_usd"])) for i in items if i["cost_usd"] is not None),
                                            Decimal("0"))),
                       "cost_unknown_calls": sum(i["cost_unknown_calls"] for i in items)}}


async def costs() -> dict:
    """비용 화면 — 오늘·이번 달 합계(달러) + 모델별·기능(에이전트)별·사용자 구분별 + 데모 하루 상한 대비 + 환율.

    합계는 AI_AGENT_STEP(kind=llm) 의 COST_USD 를 더한 값이라 실행 기록 합과 같다(테스트로 확인).
    사용자 구분은 단계가 속한 실행(AI_AGENT_RUN.USER_TYPE)에서 가져온다.
    """
    from ..agents import budget
    from .fx_rate import usd_krw

    pool = get_pool()
    fx = await usd_krw(pool)
    out = {"trace_enabled": tracing.trace_enabled(), "usd_enabled": tracing.schema_v2(),
           "fx": fx, "budget": await budget.status(pool), "periods": {}}
    if not (tracing.trace_enabled() and tracing.schema_v2()):
        return out
    periods = {"today": "date_trunc('day', now())", "month": "date_trunc('month', now())"}
    async with pool.acquire() as conn:
        for name, since in periods.items():
            base = ('FROM public."AI_AGENT_STEP" s JOIN public."AI_AGENT_RUN" r USING ("RUN_ID") '
                    f"WHERE s.\"KIND\" = 'llm' AND s.\"STARTED_AT\" >= {since}")
            agg = ('count(*) AS calls, COALESCE(sum(s."INPUT_TOKENS"),0) AS in_tok, '
                   'COALESCE(sum(s."OUTPUT_TOKENS"),0) AS out_tok, COALESCE(sum(s."COST_USD"),0) AS cost, '
                   'count(*) FILTER (WHERE s."COST_USD" IS NULL AND s."ERROR" IS NULL) AS unknown')
            tot = await conn.fetchrow(f"SELECT {agg} {base}")

            async def by(col: str) -> list[dict]:
                rows = await conn.fetch(f"SELECT {col} AS k, {agg} {base} GROUP BY 1 ORDER BY cost DESC, calls DESC")
                return [{"key": r["k"], "calls": r["calls"], "input_tokens": int(r["in_tok"]),
                         "output_tokens": int(r["out_tok"]), "cost_usd": _num(r["cost"]),
                         "cost_unknown_calls": r["unknown"]} for r in rows]

            out["periods"][name] = {
                "calls": tot["calls"], "input_tokens": int(tot["in_tok"]), "output_tokens": int(tot["out_tok"]),
                "cost_usd": _num(tot["cost"]), "cost_unknown_calls": tot["unknown"],
                "by_model": await by('s."PROVIDER" || \':\' || s."MODEL"'),
                "by_agent": await by('s."AGENT_ID"'),
                "by_user_type": await by('COALESCE(r."USER_TYPE", \'unknown\')'),
            }
    return out


def graph_mermaid(visited: list[str] | None = None) -> str:
    """채팅 그래프 mermaid. visited 노드는 강조(class visited)."""
    from ..agents.graph import mermaid

    text = mermaid()
    if visited:
        nodes = [n for n in dict.fromkeys(visited) if n.replace("_", "").isalnum()]
        if nodes:
            text += "\n\tclassDef visited fill:#dbeafe,stroke:#2563eb,stroke-width:2px;\n"
            text += f"\tclass {','.join(nodes)} visited;\n"
    return text


GRAPH_NODES = ("pre_guard", "router", "clarify", "product_agent", "incident_agent", "faq_agent", "router_llm",
               "finalize")


def visited_nodes(run: dict) -> list[str]:
    """실행 단계 이름을 그래프 노드 이름으로 (router_llm 은 이름 그대로, 도구·llm 단계는 제외)."""
    out = ["__start__"]
    for s in run.get("steps") or []:
        if s["kind"] in ("guard", "router", "agent", "finalize") and s["name"] in GRAPH_NODES:
            out.append(s["name"])
    out.append("__end__")
    return out
