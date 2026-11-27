"""db/30_agent_trace.sql 을 적용하기 전(새 테이블·컬럼 없음)에도 기존 기능이 깨지지 않는지.

파일럿 검토 지적: 새 컬럼을 SELECT/INSERT 에 넣은 곳이 있으면, 컬럼이 없을 때 기존 조회가 500 이 될 수 있다.
다온뱅크에서 새 컬럼(AI_LLM_CALL_LOG.RUN_ID·STEP_ID)을 쓰는 곳은 두 곳뿐이고, 둘 다 실행 기록이 켜져 있을 때만 쓴다.
  1. finalize 의 LLM 로그 INSERT
  2. 관리자 LLM 호출 상세 SELECT (admin_observability.get_llm_call)
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime

from app.agents import tracing
from tests.conftest import FakeDB, FakePool, row


class _MissingColumnConn:
    """RUN_ID·STEP_ID·AI_AGENT_* 를 쓰는 SQL 이 오면 PG 처럼 '컬럼/테이블 없음' 오류를 낸다."""

    def __init__(self, calls):
        self.calls = calls

    def _check(self, sql):
        self.calls.append(sql)
        if '"RUN_ID"' in sql or '"STEP_ID"' in sql or "AI_AGENT_" in sql:
            raise RuntimeError('column "RUN_ID" does not exist')

    async def fetchrow(self, sql, *a):
        self._check(sql)
        if 'FROM public."AI_LLM_CALL_LOG"' in sql:
            return {"LLM_CALL_ID": 1, "TRACE_ID": "t", "SPAN_ID": None, "CALLED_AT": datetime(2026, 1, 1),
                    "AUDIENCE_CD": "USER", "CACHE_HIT_YN": "N", "MODEL_NAME": "m", "PURPOSE_CD": "CHATBOT_RAG",
                    "PROMPT_TOKENS": 1, "COMPLETION_TOKENS": 1, "LATENCY_MS": 1, "STATUS_CD": "OK",
                    "ERROR_MESSAGE": None, "SYSTEM_PROMPT": "s", "USER_PROMPT": "u", "RAW_QUESTION": "q",
                    "REWRITTEN_QUERY": "q", "RETRIEVED_CONTEXT": "[]", "RESPONSE_TEXT": "a"}
        return None

    async def fetch(self, sql, *a):
        self._check(sql)
        return []

    async def fetchval(self, sql, *a):
        self._check(sql)
        return 0


class _Pool:
    def __init__(self):
        self.calls = []

    @asynccontextmanager
    async def _acq(self):
        yield _MissingColumnConn(self.calls)

    def acquire(self):
        return self._acq()


async def test_startup_check_turns_trace_off():
    db = FakeDB()
    db.schema_ok = 0
    assert await tracing.check_schema(FakePool(db)) is False
    assert not tracing.trace_enabled()


async def test_llm_call_detail_works_without_new_columns(monkeypatch):
    import app.db as appdb
    from app.service.admin_observability import get_llm_call

    pool = _Pool()
    monkeypatch.setattr(appdb, "pool", pool)
    tracing.set_schema_ok(False)
    try:
        d = await get_llm_call(1)
    finally:
        tracing.set_schema_ok(None)
    assert d["llm_call_id"] == 1 and d["run_id"] is None
    assert not any('"RUN_ID"' in s for s in pool.calls)


async def test_chat_without_new_columns_uses_legacy_insert(db, tokens, fake_llm):
    """VECTOR(LLM 로그를 쓰는 경로)도 새 컬럼 없이 전환 전 INSERT 그대로."""
    from app.service import chatbot

    tracing.set_schema_ok(False)
    db.search_rows = [row(31, "TERMS", "약관 · 제1조", "본문", 0.4)]
    m = (await chatbot.chat_send(999999, "약관 질문입니다 예금", None, tokens))["assistant_message"]
    assert m["rag_tier_cd"] == "VECTOR" and m["run_id"] is None
    sqls = [c[1] for c in db.calls if isinstance(c[1], str)]
    assert not any('"RUN_ID"' in s or "AI_AGENT_" in s for s in sqls)
    assert len(db.llm_logs) == 1


async def test_agent_runs_api_service_without_tables():
    from app.service import agent_runs

    tracing.set_schema_ok(False)
    try:
        assert (await agent_runs.list_runs(entry=None, route=None, status=None, q=None, days=7, limit=10,
                                           offset=0))["trace_enabled"] is False
        assert await agent_runs.get_run("00000000-0000-0000-0000-000000000000") is None
        assert (await agent_runs.usage(7))["trace_enabled"] is False
    finally:
        tracing.set_schema_ok(None)
