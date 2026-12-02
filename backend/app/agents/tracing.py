"""실행 기록 — AI_AGENT_RUN(요청 1건) · AI_AGENT_STEP(라우터·에이전트·도구·LLM 단계).

- 요청마다 Trace 1개를 만들고 contextvar 로 흘려보낸다. 노드·도구·LLM 어댑터·콜백이 단계를 더한다.
- 저장은 요청 끝에 한 번(채팅: finalize 가 메시지 INSERT 와 같은 연결·트랜잭션 안 SAVEPOINT 로).
- 기록에는 개인정보를 가린 200자 요약만 남긴다. 키·비밀번호는 남기지 않는다.
  회원(실제 고객) 내용이 들어간 실행은 요약 대신 구조만(예: "[글 23자]") — 공통 작업 8 원문 저장 원칙.
- LLM 시도마다 CallRecord(agents/calllog.py) 를 모아 실행 기록과 같이 AI_LLM_CALL_LOG 에 쓴다(db/32 가 있을 때).
- 시작할 때 새 테이블·컬럼이 있는지 확인한다(check_schema). 없으면 기록을 끈다
  → 라이브 DB 에 db/30_agent_trace.sql 을 적용하기 전에 배포해도 지금과 똑같이 동작.
"""

from __future__ import annotations

import re
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

import structlog
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.outputs import LLMResult

from ..config import settings
from ..logging_setup import mask_account_no, mask_ssn
from ..service.chatbot_redact import redact_for_user
from .config import max_steps, price_table

log = structlog.get_logger("agents.tracing")

_SCHEMA_OK: bool | None = None  # None=아직 확인 안 함
_SCHEMA_V2: bool = False         # db/31: COST_USD·USER_TYPE·REQUESTED_MODEL 컬럼이 있으면 True


def trace_enabled() -> bool:
    return bool(settings.AGENT_TRACE_ENABLED) and _SCHEMA_OK is True


async def check_schema(pool) -> bool:
    """AI_AGENT_RUN·AI_AGENT_STEP·AI_LLM_CALL_LOG.RUN_ID 가 있으면 True. 앱 시작 시 1회."""
    global _SCHEMA_OK
    try:
        async with pool.acquire() as conn:
            n = await conn.fetchval(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_schema = 'public' AND ("
                "  (table_name = 'AI_AGENT_RUN' AND column_name = 'RUN_ID') OR "
                "  (table_name = 'AI_AGENT_STEP' AND column_name = 'STEP_ID') OR "
                "  (table_name = 'AI_LLM_CALL_LOG' AND column_name = 'RUN_ID'))"
            )
        _SCHEMA_OK = int(n or 0) == 3
        async with pool.acquire() as conn:
            n2 = await conn.fetchval(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_schema = 'public' AND ("
                "  (table_name = 'AI_AGENT_RUN' AND column_name IN ('TOTAL_COST_USD','USER_TYPE','REQUESTED_MODEL')) OR "
                "  (table_name = 'AI_AGENT_STEP' AND column_name = 'COST_USD'))"
            )
        set_schema_v2(int(n2 or 0) == 4)
        from .calllog import check_schema_v3

        await check_schema_v3(pool)
    except Exception:
        log.exception("agent_trace_schema_check_failed")
        _SCHEMA_OK = False
    if not _SCHEMA_OK:
        log.error("agent_trace_disabled", reason="db/30_agent_trace.sql 미적용 — 실행 기록만 끄고 기존 기능은 그대로 동작")
    elif not _SCHEMA_V2:
        log.error("agent_trace_usd_disabled", reason="db/31_ai_settings.sql 미적용 — 달러 비용·사용자 구분 없이 기록")
    return bool(_SCHEMA_OK)


def set_schema_v2(value: bool) -> None:
    global _SCHEMA_V2
    _SCHEMA_V2 = bool(value)


def schema_v2() -> bool:
    return _SCHEMA_V2


def set_schema_ok(value: bool | None) -> None:
    """테스트용."""
    global _SCHEMA_OK
    _SCHEMA_OK = value


# ---------------------------------------------------------------------------
# 요약 + 마스킹
# ---------------------------------------------------------------------------

_SSN_RE = re.compile(r"\b\d{6}-?[1-4]\d{6}\b")
_ACCOUNT_RE = re.compile(r"\b\d{3,6}-\d{2,6}-\d{2,8}\b|\b\d{10,14}\b")
_PHONE_RE = re.compile(r"\b01[016789]-?\d{3,4}-?\d{4}\b")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_SECRET_RE = re.compile(r"(Bearer\s+[A-Za-z0-9._\-]+|gsk_[A-Za-z0-9]+|sk-[A-Za-z0-9_\-]{8,}|hf_[A-Za-z0-9]{8,}|eyJ[A-Za-z0-9._\-]{10,})")


def mask_text(text: str) -> str:
    s = _SECRET_RE.sub("***", text)
    s = _EMAIL_RE.sub("***@***", s)
    s = _SSN_RE.sub(lambda m: mask_ssn(m.group(0)), s)
    s = _PHONE_RE.sub(lambda m: m.group(0)[:3] + "-****-****", s)
    s = _ACCOUNT_RE.sub(lambda m: mask_account_no(m.group(0)), s)
    return redact_for_user(s) or ""


def shape(value: Any) -> str | None:
    """원문 없이 구조만 — 회원 내용이 들어간 실행의 요약 대신."""
    if value is None:
        return None
    if isinstance(value, str):
        return f"[글 {len(value)}자]"
    if isinstance(value, (list, tuple)):
        return f"[목록 {len(value)}건]"
    if isinstance(value, dict):
        keys = list(value.keys())[:8]
        return f"[키 {len(value)}개: {', '.join(map(str, keys))}]"
    return f"[{type(value).__name__}]"


def summarize(value: Any, limit: int = 200) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    s = mask_text(value.replace("\n", " ").strip())
    return s if len(s) <= limit else s[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# 비용
# ---------------------------------------------------------------------------

def price_of(provider: str | None, model: str | None) -> dict:
    return ((price_table().get("models") or {}).get(provider or "") or {}).get(model or "") or {}


def cost_usd(provider: str | None, model: str | None, in_tok: int | None, out_tok: int | None) -> Decimal | None:
    """토큰 × 단가(100만 토큰당 달러). 단가·토큰 중 하나라도 없으면 None("단가 없음"). 원화는 화면에서 ECOS 환율로."""
    if in_tok is None or out_tok is None or not provider or not model:
        return None
    entry = price_of(provider, model)
    pin, pout = entry.get("input"), entry.get("output")
    if pin is None or pout is None:
        return None
    usd = (Decimal(str(pin)) * in_tok + Decimal(str(pout)) * out_tok) / Decimal(1_000_000)
    return usd.quantize(Decimal("0.00000001"))


# ---------------------------------------------------------------------------
# Trace / Step
# ---------------------------------------------------------------------------

class StepLimitExceeded(RuntimeError):
    pass


@dataclass
class Step:
    seq: int
    kind: str                      # guard | router | agent | tool | llm | finalize
    name: str
    agent_id: str | None = None
    parent_step_id: uuid.UUID | None = None
    step_id: uuid.UUID = field(default_factory=uuid.uuid4)
    provider: str | None = None
    model: str | None = None
    input_summary: str | None = None
    output_summary: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: Decimal | None = None
    latency_ms: int | None = None
    started_at: datetime = field(default_factory=datetime.now)
    error: str | None = None
    raw: bool = True               # False 면 요약 대신 구조만(회원 내용)
    _t0: float = field(default_factory=time.perf_counter, repr=False)

    def done(self, output: Any = None, *, error: str | None = None) -> None:
        self.latency_ms = max(0, int((time.perf_counter() - self._t0) * 1000))
        if output is not None:
            self.output_summary = summarize(output) if self.raw else shape(output)
        if error:
            self.error = mask_text(error)[:500]


@dataclass
class Trace:
    entry: str                     # chat | fds | admin | eval
    request: str | None = None
    user_ref: str | None = None
    audience: str | None = None
    session_id: int | None = None
    parent_run_id: uuid.UUID | None = None
    user_type: str | None = None          # admin | member | demo | system
    requested_model: str | None = None    # 사용자가 고른 모델 "제공사:모델" (자동이면 None)
    content_owner: str | None = None      # 프롬프트 내용의 주인(admin|member|demo|system). 없으면 user_type
    run_id: uuid.UUID = field(default_factory=uuid.uuid4)
    started_at: datetime = field(default_factory=datetime.now)
    steps: list[Step] = field(default_factory=list)
    route: str | None = None
    status: str = "ok"
    outcome: str | None = None
    error: str | None = None
    calls: list = field(default_factory=list)   # CallRecord — LLM 시도마다(실패·대체 포함)
    _stack: list[Step] = field(default_factory=list, repr=False)
    _counts: dict[str, int] = field(default_factory=dict, repr=False)

    # --- 원문 정책 ---
    @property
    def owner(self) -> str:
        """프롬프트에 들어간 내용의 주인. 채팅인데 모르면 회원으로 본다(원문을 남기지 않는 쪽)."""
        return self.content_owner or self.user_type or ("member" if self.entry == "chat" else "system")

    @property
    def raw(self) -> bool:
        from .calllog import raw_allowed

        return raw_allowed(self.owner)

    def summary_of(self, value: Any) -> str | None:
        return summarize(value) if self.raw else shape(value)

    # --- 단계 기록 ---
    def current_parent(self) -> Step | None:
        return self._stack[-1] if self._stack else None

    def add(self, kind: str, name: str, *, agent_id: str | None = None, input: Any = None,
            parent: Step | None = None) -> Step:
        par = parent if parent is not None else self.current_parent()
        st = Step(seq=len(self.steps) + 1, kind=kind, name=name, agent_id=agent_id,
                  parent_step_id=par.step_id if par else None, input_summary=self.summary_of(input),
                  raw=self.raw)
        self.steps.append(st)
        return st

    @contextmanager
    def span(self, kind: str, name: str, *, agent_id: str | None = None, input: Any = None):
        """에이전트·라우터처럼 자식 단계를 갖는 단계. with 블록 안에서 더한 단계가 자식이 된다."""
        st = self.add(kind, name, agent_id=agent_id, input=input)
        self._stack.append(st)
        try:
            yield st
        except Exception as e:
            st.done(error=f"{type(e).__name__}: {e}")
            raise
        finally:
            self._stack.pop()
            if st.latency_ms is None:
                st.done()

    def count_step(self, agent_id: str | None) -> None:
        """max_steps(도구 호출 + LLM 호출 수) 검사."""
        if not agent_id:
            return
        n = self._counts.get(agent_id, 0) + 1
        if n > max_steps(agent_id):
            raise StepLimitExceeded(f"{agent_id} max_steps={max_steps(agent_id)} 초과")
        self._counts[agent_id] = n

    def steps_of(self, agent_id: str) -> int:
        return self._counts.get(agent_id, 0)

    # --- 합계 ---
    @property
    def total_input_tokens(self) -> int:
        return sum(s.input_tokens or 0 for s in self.steps if s.kind == "llm")

    @property
    def total_output_tokens(self) -> int:
        return sum(s.output_tokens or 0 for s in self.steps if s.kind == "llm")

    @property
    def total_cost_usd(self) -> Decimal | None:
        llm = [s for s in self.steps if s.kind == "llm" and (s.input_tokens or s.output_tokens)]
        if not llm:
            return Decimal("0")
        if any(s.cost_usd is None for s in llm):
            return None  # 단가 없음
        return sum((s.cost_usd for s in llm), Decimal("0"))

    def close(self, *, status: str, outcome: str | None, route: str | None = None, error: str | None = None) -> None:
        self.status, self.outcome = status, outcome
        if route:
            self.route = route
        if error:
            self.error = error[:1000]

    # --- 저장 ---
    async def persist(self, conn) -> bool:
        """같은 연결에서 RUN 1행 + STEP 여러 행. 호출하는 쪽이 SAVEPOINT 로 감싼다."""
        if not trace_enabled():
            return False
        v2 = _SCHEMA_V2  # db/31 이 없으면 전과 같은 컬럼만 (원화 비용 컬럼은 더 쓰지 않음 → NULL)
        run_cols = ('"RUN_ID", "PARENT_RUN_ID", "STARTED_AT", "FINISHED_AT", "ENTRY", "USER_REF", "AUDIENCE_CD", '
                    '"SESSION_ID", "REQUEST_SUMMARY", "ROUTE", "STATUS", "OUTCOME", '
                    '"TOTAL_INPUT_TOKENS", "TOTAL_OUTPUT_TOKENS", "ERROR"')
        run_args = [self.run_id, self.parent_run_id, self.started_at, self.entry, self.user_ref, self.audience,
                    self.session_id, self.summary_of(self.request), self.route, self.status, self.outcome,
                    self.total_input_tokens, self.total_output_tokens, self.error]
        if v2:
            run_cols += ', "TOTAL_COST_USD", "USER_TYPE", "REQUESTED_MODEL"'
            run_args += [self.total_cost_usd, self.user_type, self.requested_model]
        ph = ["$1", "$2", "$3", "now()"] + [f"${i}" for i in range(4, len(run_args) + 1)]
        await conn.execute(f'INSERT INTO public."AI_AGENT_RUN" ({run_cols}) VALUES ({",".join(ph)})', *run_args)
        if self.steps:
            step_cols = ('"STEP_ID", "RUN_ID", "PARENT_STEP_ID", "SEQ", "KIND", "NAME", "AGENT_ID", "PROVIDER", "MODEL", '
                         '"INPUT_SUMMARY", "OUTPUT_SUMMARY", "INPUT_TOKENS", "OUTPUT_TOKENS", "LATENCY_MS", '
                         '"STARTED_AT", "ERROR"')
            rows = [
                [s.step_id, self.run_id, s.parent_step_id, s.seq, s.kind, s.name, s.agent_id, s.provider,
                 s.model, s.input_summary, s.output_summary, s.input_tokens, s.output_tokens,
                 s.latency_ms, s.started_at, s.error] + ([s.cost_usd] if v2 else [])
                for s in self.steps
            ]
            if v2:
                step_cols += ', "COST_USD"'
            phs = ",".join(f"${i}" for i in range(1, len(rows[0]) + 1))
            await conn.executemany(f'INSERT INTO public."AI_AGENT_STEP" ({step_cols}) VALUES ({phs})', rows)
        from . import calllog

        pending = [c for c in self.calls if c.persisted_id is None]
        if pending and calllog.schema_v3():
            try:
                async with conn.transaction():  # SAVEPOINT — 호출 기록이 실패해도 실행 기록은 남김
                    await calllog.insert_calls(conn, pending, self.owner, self.run_id)
            except Exception:
                log.exception("ai_call_log_insert_failed", run_id=str(self.run_id))
        return True

    async def persist_alone(self, pool) -> bool:
        """채팅 외(FDS·FAQ 초안·답변 평가) 진입점용 — 자기 연결에서 저장. 실패해도 본 흐름엔 영향 없음."""
        if not trace_enabled():
            return False
        try:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    return await self.persist(conn)
        except Exception:
            log.exception("agent_trace_persist_failed", run_id=str(self.run_id), entry=self.entry)
            return False


_current: ContextVar[Trace | None] = ContextVar("agent_trace", default=None)


def current_trace() -> Trace | None:
    return _current.get()


@contextmanager
def use_trace(trace: Trace):
    token = _current.set(trace)
    try:
        yield trace
    finally:
        try:
            _current.reset(token)
        except ValueError:  # 이벤트 루프 종료 등으로 다른 Context 에서 정리될 때
            pass


# ---------------------------------------------------------------------------
# LangChain 콜백 — LLM 호출마다 STEP(kind=llm), usage 는 응답 값 그대로
# ---------------------------------------------------------------------------

class TraceCallbackHandler(AsyncCallbackHandler):
    """on_chat_model_start 에서 단계를 열고 on_llm_end 의 usage_metadata 로 토큰을 채운다.

    제공사·모델은 어댑터가 with_config(metadata=...) 로 붙인 agent_provider / agent_model 을 쓴다
    (가짜·커스텀 모델은 ls_provider 값이 다르기 때문).
    """

    raise_error = False

    def __init__(self, trace: Trace, agent_id: str, parent: Step | None) -> None:
        self.trace = trace
        self.agent_id = agent_id
        self.parent = parent
        self._open: dict[uuid.UUID, Step] = {}
        self.last_step: Step | None = None

    def _start(self, run_id, metadata, prompt_text: str) -> None:
        md = metadata or {}
        st = self.trace.add("llm", md.get("agent_model") or "llm", agent_id=self.agent_id,
                            input=prompt_text, parent=self.parent)
        st.provider = md.get("agent_provider")
        st.model = md.get("agent_model")
        self._open[run_id] = st
        self.last_step = st

    async def on_chat_model_start(self, serialized, messages, *, run_id, metadata=None, **kw):
        last = messages[0][-1] if messages and messages[0] else None
        self._start(run_id, metadata, getattr(last, "content", "") if last is not None else "")

    async def on_llm_start(self, serialized, prompts, *, run_id, metadata=None, **kw):
        self._start(run_id, metadata, prompts[0] if prompts else "")

    async def on_llm_end(self, response: LLMResult, *, run_id, **kw):
        st = self._open.pop(run_id, None)
        if st is None:
            return
        text, usage, model_name = None, None, None
        try:
            gen = response.generations[0][0]
            msg = getattr(gen, "message", None)
            text = gen.text
            if msg is not None:
                usage = getattr(msg, "usage_metadata", None)
                model_name = (getattr(msg, "response_metadata", None) or {}).get("model_name")
        except (IndexError, AttributeError):
            pass
        if usage:
            st.input_tokens = usage.get("input_tokens")
            st.output_tokens = usage.get("output_tokens")
        if model_name and not st.model:
            st.model = model_name
        st.cost_usd = cost_usd(st.provider, st.model, st.input_tokens, st.output_tokens)
        if st.cost_usd is not None:
            from .budget import add_spent

            add_spent(st.cost_usd)
        st.done(text)

    async def on_llm_error(self, error, *, run_id, **kw):
        st = self._open.pop(run_id, None)
        if st is not None:
            st.done(error=f"{type(error).__name__}: {error}")
