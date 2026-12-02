"""AI 호출 기록 — LLM 시도 1건 = AI_LLM_CALL_LOG 1행 (공통 작업 8, db/32).

- 어댑터(ainvoke_llm)와 시험 호출(check_model)이 시도마다 CallRecord 를 만든다. 실패·빈 답·2순위 대체도 한 줄씩.
- 실행(Trace) 안이면 실행 기록을 저장할 때 같이 쓰고(채팅은 finalize 의 같은 트랜잭션), 밖이면 혼자 쓴다.
- 원문 저장 원칙(2026-12-02 사용자 결정): 프롬프트에 들어간 내용의 주인(owner)으로 가른다.
    admin(관리자 본인) · demo(데모 계정) · system(자동 작업·시험 호출) → 개인정보를 가린 원문(보관 기간 뒤 비움)
    member(실제 회원) → 원문 없이 숫자·구조만(TEXT_SHAPE: 칸 이름·글자 수·출력 JSON 키)
  시스템 프롬프트(우리가 쓴 지시문)는 누구 호출이든 해시 버전으로 AI_PROMPT_TEXT 에 한 번만.
- 오류 원문은 누구 호출이든 키 모양·개인정보를 가려 500자까지.
- 원문 칸마다 상한(AI_CALL_TEXT_MAX_BYTES 의 절반)을 넘으면 자르고 TRUNCATED_YN='Y'.
- db/32 가 없으면(check_schema) 이 기록은 꺼지고, 챗봇 성공 호출만 예전 칸으로 남는다(회원 원문은 그때도 비움).
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

import structlog

from ..config import settings

log = structlog.get_logger("agents.calllog")

RAW_OWNERS = frozenset({"admin", "demo", "system"})

# classify_error 종류 → 화면·다른 프로젝트와 같은 오류 이름 (Latent 기준 모양)
ERROR_CODE = {
    "credit": "no_credit", "rate_limit": "rate_limited", "quota": "quota", "timeout": "timeout",
    "not_found": "no_model", "auth": "bad_key", "no_key": "bad_key", "empty": "empty", "error": "error",
}

PURPOSE = {
    "faq_agent": "CHATBOT_RAG", "router": "ROUTER", "fds_explain_agent": "FDS_EXPLAIN",
    "answer_eval_agent": "RAG_EVAL", "faq_draft_agent": "FAQ_DRAFT", "query_rewrite": "QUERY_REWRITE",
    "model_check": "MODEL_CHECK",
}

_SCHEMA_V3: bool = False
_V3_COLUMNS = ("AGENT_ID", "OWNER_TYPE", "PROVIDER", "MODEL_RANK", "SETTINGS", "SYSTEM_HASH", "RAW_TEXT_YN",
               "TEXT_SHAPE", "OUTPUT_JSON", "TOOL_CALLS", "ERROR_KIND", "COST_USD", "CACHE_READ_TOKENS",
               "CACHE_WRITE_TOKENS", "TRUNCATED_YN", "TEXT_PURGED_AT", "RUN_ID")


def schema_v3() -> bool:
    return _SCHEMA_V3


def set_schema_v3(value: bool) -> None:
    global _SCHEMA_V3
    _SCHEMA_V3 = bool(value)


async def check_schema_v3(pool) -> bool:
    """db/32 (새 컬럼 16개 + RUN_ID + AI_PROMPT_TEXT) 가 있으면 True. 앱 시작 시 1회."""
    try:
        async with pool.acquire() as conn:
            n = await conn.fetchval(
                "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' AND "
                "table_name = 'AI_LLM_CALL_LOG' AND column_name = ANY($1::text[])", list(_V3_COLUMNS))
            t = await conn.fetchval(
                "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' "
                "AND table_name = 'AI_PROMPT_TEXT' AND column_name = 'AGENT_ID'")
        set_schema_v3(int(n or 0) == len(_V3_COLUMNS) and int(t or 0) == 1)
    except Exception:
        log.exception("ai_call_log_schema_check_failed")
        set_schema_v3(False)
    if not _SCHEMA_V3:
        log.error("ai_call_log_v3_disabled", reason="db/32_ai_call_log.sql 미적용 — 챗봇 성공 호출만 예전 칸으로 기록")
    return _SCHEMA_V3


# ---------------------------------------------------------------------------
# 원문 정책
# ---------------------------------------------------------------------------

def raw_allowed(owner: str | None) -> bool:
    return owner in RAW_OWNERS


def prompt_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def cap_bytes(text: str | None, limit: int) -> tuple[str | None, bool]:
    """utf-8 바이트 상한으로 자른다(글자 중간을 끊지 않음). (잘린 글, 잘렸는지)."""
    if text is None:
        return None, False
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text, False
    return raw[:limit].decode("utf-8", errors="ignore") + "\n…(잘림)", True


def masked(text: str | None) -> str | None:
    if text is None:
        return None
    from .tracing import mask_text

    return mask_text(text)


def parse_output_json(text: str | None) -> Any:
    """구조화 출력이면 JSON 값. 코드블록·잡문이 끼어도 첫 {…} 를 시도. 아니면 None."""
    if not text:
        return None
    s = text.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s)
    for cand in (s, (re.search(r"\{.*\}", s, re.DOTALL) or [None])[0]):
        if not cand:
            continue
        try:
            v = json.loads(cand)
        except (ValueError, TypeError):
            continue
        if isinstance(v, (dict, list)):
            return v
    return None


def json_keys(v: Any) -> list[str] | None:
    if isinstance(v, dict):
        return list(v.keys())[:30]
    if isinstance(v, list) and v and isinstance(v[0], dict):
        return list(v[0].keys())[:30]
    return None


# ---------------------------------------------------------------------------
# 기록 1건
# ---------------------------------------------------------------------------

@dataclass
class CallRecord:
    agent_id: str
    provider: str | None
    model: str | None
    rank: int | None
    system: str | None
    user: str | None
    output: str | None = None
    status: str = "OK"                     # OK | ERROR | EMPTY
    error_kind: str | None = None          # ERROR_CODE 값
    error_message: str | None = None
    latency_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    cost_usd: Decimal | None = None
    settings: dict | None = None
    step_id: uuid.UUID | None = None
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    called_at: datetime = field(default_factory=datetime.now)
    # 챗봇(faq_agent) 이 채우는 칸
    raw_question: str | None = None
    rewritten: str | None = None
    retrieved_context_json: str | None = None
    audience: str | None = None
    cache_hit: bool = False
    created_by: str | None = None
    persisted_id: int | None = None

    @property
    def purpose(self) -> str:
        return PURPOSE.get(self.agent_id, (self.agent_id or "LLM").upper()[:20])


def shape_of(rec: CallRecord, out_json: Any) -> dict:
    shape: dict[str, Any] = {}
    for name, val in (("system", rec.system), ("user", rec.user), ("question", rec.raw_question),
                      ("rewritten_query", rec.rewritten), ("output", rec.output)):
        if val is not None:
            shape[f"{name}_chars"] = len(val)
    if rec.retrieved_context_json:
        try:
            shape["context_chunks"] = len(json.loads(rec.retrieved_context_json) or [])
        except (ValueError, TypeError):
            pass
    keys = json_keys(out_json)
    if keys:
        shape["output_json_keys"] = keys
    return shape


def row_values(rec: CallRecord, owner: str | None, run_id) -> dict[str, Any]:
    """AI_LLM_CALL_LOG 1행의 칸 값. 원문은 owner 정책에 따라 가린 값 또는 NULL."""
    from .llm import _clean

    raw = raw_allowed(owner)
    half = max(1024, int(settings.AI_CALL_TEXT_MAX_BYTES) // 2)
    out_json = parse_output_json(rec.output)
    truncated = False

    def keep(text: str | None, limit: int = half) -> str | None:
        nonlocal truncated
        if not raw or text is None:
            return None
        t, cut = cap_bytes(masked(text), limit)
        truncated = truncated or cut
        return t

    out_json_val = None
    if raw and out_json is not None:
        try:
            out_json_val = json.loads(masked(json.dumps(out_json, ensure_ascii=False)) or "null")
        except (ValueError, TypeError):
            out_json_val = {"keys": json_keys(out_json)}
    err = _clean(rec.error_message)[:500] if rec.error_message else None
    return {
        "TRACE_ID": rec.trace_id,
        "CALLED_AT": rec.called_at,
        "MODEL_NAME": (rec.model or "")[:50] or None,
        "PURPOSE_CD": rec.purpose,
        "PROMPT_TOKENS": rec.input_tokens or 0 if rec.status == "OK" else rec.input_tokens,
        "COMPLETION_TOKENS": rec.output_tokens or 0 if rec.status == "OK" else rec.output_tokens,
        "LATENCY_MS": rec.latency_ms,
        "STATUS_CD": rec.status,
        "ERROR_MESSAGE": masked(err),
        "CREATED_BY": (rec.created_by or "SYSTEM")[:20],
        "SYSTEM_PROMPT": None,                     # 원문은 AI_PROMPT_TEXT 에 해시로
        "USER_PROMPT": keep(rec.user),
        "RAW_QUESTION": keep(rec.raw_question, 8192),
        "REWRITTEN_QUERY": keep(rec.rewritten, 8192),
        "RETRIEVED_CONTEXT": rec.retrieved_context_json,  # 우리 약관·FAQ 조각 메타(회원 내용 아님)
        "RESPONSE_TEXT": keep(rec.output),
        "CACHE_HIT_YN": "Y" if rec.cache_hit else "N",
        "AUDIENCE_CD": rec.audience,
        "RUN_ID": run_id,
        "STEP_ID": rec.step_id,
        "AGENT_ID": rec.agent_id,
        "OWNER_TYPE": owner,
        "PROVIDER": rec.provider,
        "MODEL_RANK": rec.rank,
        "SETTINGS": json.dumps(rec.settings, ensure_ascii=False) if rec.settings else None,
        "SYSTEM_HASH": prompt_hash(rec.system) if rec.system else None,
        "RAW_TEXT_YN": "Y" if raw else "N",
        "TEXT_SHAPE": json.dumps(shape_of(rec, out_json), ensure_ascii=False),
        "OUTPUT_JSON": json.dumps(out_json_val, ensure_ascii=False) if out_json_val is not None else None,
        "TOOL_CALLS": None,                        # 도구는 LLM 이 아니라 코드가 부름 → 실행 단계(kind=tool)에
        "ERROR_KIND": rec.error_kind,
        "COST_USD": rec.cost_usd,
        "CACHE_READ_TOKENS": rec.cache_read_tokens,
        "CACHE_WRITE_TOKENS": rec.cache_write_tokens,
        "TRUNCATED_YN": "Y" if truncated else "N",
    }


_JSONB = {"RETRIEVED_CONTEXT", "SETTINGS", "TEXT_SHAPE", "OUTPUT_JSON", "TOOL_CALLS"}


def insert_sql(cols: list[str]) -> str:
    names = ", ".join(f'"{c}"' for c in cols)
    phs = ", ".join(f"${i}::jsonb" if c in _JSONB else f"${i}" for i, c in enumerate(cols, start=1))
    return (f'INSERT INTO public."AI_LLM_CALL_LOG" ({names}, "DELETE_YN") VALUES ({phs}, \'N\') '
            'RETURNING "LLM_CALL_ID"')


_PROMPT_SQL = ('INSERT INTO public."AI_PROMPT_TEXT" ("HASH", "AGENT_ID", "TEXT") VALUES ($1, $2, $3) '
               'ON CONFLICT ("HASH") DO UPDATE SET "LAST_SEEN" = now()')


async def insert_call(conn, rec: CallRecord, owner: str | None, run_id=None) -> int:
    """호출 1건 + 시스템 프롬프트 버전. 같은 연결에서(호출하는 쪽이 트랜잭션·SAVEPOINT)."""
    if rec.system:
        await conn.execute(_PROMPT_SQL, prompt_hash(rec.system), rec.agent_id, rec.system)
    vals = row_values(rec, owner, run_id)
    cols = list(vals.keys())
    rec.persisted_id = int(await conn.fetchval(insert_sql(cols), *[vals[c] for c in cols]))
    return rec.persisted_id


async def insert_calls(conn, recs: list[CallRecord], owner: str | None, run_id=None) -> None:
    for rec in recs:
        if rec.persisted_id is None:
            await insert_call(conn, rec, owner, run_id)


async def write_alone(rec: CallRecord, owner: str = "system") -> None:
    """실행(Trace) 밖의 호출(시험 호출·스크립트) — 자기 연결에서. 실패해도 본 흐름엔 영향 없음."""
    if not _SCHEMA_V3:
        return
    from ..db import get_pool

    try:
        pool = get_pool()
    except RuntimeError:
        return
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await insert_call(conn, rec, owner, None)
    except Exception:
        log.exception("ai_call_log_write_failed", agent_id=rec.agent_id)


async def record(rec: CallRecord) -> None:
    """지금 실행이 있으면 거기에 모으고(실행 기록 저장 때 같이 씀), 없으면 바로 혼자 쓴다."""
    from .tracing import current_trace

    trace = current_trace()
    if trace is not None:
        trace.calls.append(rec)
    else:
        await write_alone(rec, "system")
