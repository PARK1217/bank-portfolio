"""실행 기록 저장 · 스키마 확인 테스트."""

from __future__ import annotations

import pytest

from app.agents import tracing
from app.agents.tracing import Trace
from tests.conftest import FakeDB, FakePool


async def test_check_schema_turns_trace_off_when_migration_missing():
    db = FakeDB()
    db.schema_ok = 2  # 3개 중 2개만 있음
    assert await tracing.check_schema(FakePool(db)) is False
    assert tracing.trace_enabled() is False
    db.schema_ok = 3
    assert await tracing.check_schema(FakePool(db)) is True
    assert tracing.trace_enabled() is True


async def test_persist_writes_run_and_steps(monkeypatch):
    tracing.set_schema_ok(True)
    db = FakeDB()
    t = Trace(entry="chat", request="제 계좌 110-001-123456 잔액", audience="USER", session_id=7)
    with t.span("agent", "faq_agent", agent_id="faq_agent", input="q"):
        st = t.add("llm", "m", agent_id="faq_agent")
        st.input_tokens, st.output_tokens = 10, 5
        st.done("답")
    t.close(status="ok", outcome="vector_llm", route="faq_agent")
    async with FakePool(db).acquire() as conn:
        assert await t.persist(conn) is True
    run_sql, run_args = [(c[1], c[2]) for c in db.calls if c[0] == "execute"][0]
    assert 'INSERT INTO public."AI_AGENT_RUN"' in run_sql
    assert run_args[0] == t.run_id and run_args[3] == "chat"
    assert "123456" not in run_args[7]  # 요청 요약은 가린 값
    assert run_args[11] == 10 and run_args[12] == 5
    steps = [c for c in db.calls if c[0] == "executemany"][0][2]
    assert [s[4] for s in steps] == ["agent", "llm"]
    assert steps[1][2] == steps[0][0]  # llm 단계의 부모 = 에이전트 단계


async def test_persist_skipped_when_disabled(monkeypatch):
    from app.config import settings

    tracing.set_schema_ok(True)
    monkeypatch.setattr(settings, "AGENT_TRACE_ENABLED", False)
    db = FakeDB()
    async with FakePool(db).acquire() as conn:
        assert await Trace(entry="chat").persist(conn) is False
    assert db.calls == []


def test_step_limit():
    t = Trace(entry="chat")
    for _ in range(5):
        t.count_step("faq_agent")  # agents.yaml max_steps=5
    with pytest.raises(tracing.StepLimitExceeded):
        t.count_step("faq_agent")
