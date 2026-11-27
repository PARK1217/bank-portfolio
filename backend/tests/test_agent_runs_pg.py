"""실제 PG 에서 실행 기록 저장 → 백오피스 조회 SQL 을 끝까지 돌린다 (TEST_PG_DSN 이 있을 때만).

가짜 DB 는 SQL 문법·별칭 오류를 잡지 못한다(예: ORDER BY 에서 SELECT 별칭을 식으로 쓰면 PG 오류).
빈 DB(CI)면 db/30_agent_trace.sql 의 두 CREATE TABLE 만 실행한다. 이 테스트가 넣은 행은 끝날 때 지운다.
"""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not os.getenv("TEST_PG_DSN"), reason="TEST_PG_DSN 없음")

MIGRATION = Path(__file__).resolve().parents[2] / "db" / "30_agent_trace.sql"


@pytest.fixture
async def pg_pool(monkeypatch):
    import asyncpg

    import app.db as appdb
    from app.agents import tracing

    if not MIGRATION.exists():
        pytest.skip(f"{MIGRATION} 없음 — 저장소 루트(db/)가 보이게 마운트해야 함")
    pool = await asyncpg.create_pool(os.environ["TEST_PG_DSN"], min_size=1, max_size=2)
    sql = MIGRATION.read_text(encoding="utf-8")
    stmts = re.findall(r'CREATE TABLE IF NOT EXISTS public\."AI_AGENT_(?:RUN|STEP)".*?\n\);', sql, flags=re.S)
    assert len(stmts) == 2
    async with pool.acquire() as conn:
        for stmt in stmts:
            await conn.execute(stmt)
        # 빈 DB(CI)에는 기존 로그 테이블도 없다 — 실행 상세가 연결 id 를 찾는 데 필요한 컬럼만 둔 최소 테이블
        await conn.execute('CREATE TABLE IF NOT EXISTS public."AI_LLM_CALL_LOG" '
                           '("LLM_CALL_ID" bigserial PRIMARY KEY, "RUN_ID" uuid)')
    monkeypatch.setattr(appdb, "pool", pool)
    tracing.set_schema_ok(True)
    made: list[uuid.UUID] = []
    yield pool, made
    tracing.set_schema_ok(None)
    async with pool.acquire() as conn:
        await conn.execute('DELETE FROM public."AI_AGENT_RUN" WHERE "RUN_ID" = ANY($1::uuid[])', made)
    await pool.close()


async def test_persist_then_backoffice_queries(pg_pool):
    from app.agents.tracing import Trace
    from app.service import agent_runs

    pool, made = pg_pool
    marker = f"pgtest{uuid.uuid4().hex[:8]}"
    before = await agent_runs.usage(1)
    before_faq_in = sum(i["input_tokens"] for i in before["items"] if i["agent_id"] == "faq_agent")

    t = Trace(entry="chat", request=f"예금자보호 한도 {marker}", audience="USER", session_id=1)
    with t.span("agent", "faq_agent", agent_id="faq_agent"):
        st = t.add("llm", "openai/gpt-oss-20b", agent_id="faq_agent")
        st.provider, st.model, st.input_tokens, st.output_tokens = "groq", "openai/gpt-oss-20b", 100, 20
        st.done("답")
    t.close(status="ok", outcome="vector_llm", route="faq_agent")
    child = Trace(entry="eval", request=marker, parent_run_id=t.run_id)
    child.close(status="ok", outcome="scored", route="answer_eval_agent")
    made += [t.run_id, child.run_id]
    async with pool.acquire() as conn:
        async with conn.transaction():
            assert await t.persist(conn)
            assert await child.persist(conn)

    lst = await agent_runs.list_runs(entry="chat", route="faq_agent", status="ok", q=marker, days=1, limit=10, offset=0)
    assert lst["total"] == 1 and lst["items"][0]["outcome"] == "vector_llm"
    assert lst["items"][0]["cost_krw"] is None  # 환율 없음 → 단가 확인 필요

    run = await agent_runs.get_run(str(t.run_id))
    assert [s["kind"] for s in run["steps"]] == ["agent", "llm"]
    assert run["children"][0]["entry"] == "eval" and run["children"][0]["parent_run_id"] == str(t.run_id)

    after = await agent_runs.usage(1)
    after_faq_in = sum(i["input_tokens"] for i in after["items"] if i["agent_id"] == "faq_agent")
    assert after_faq_in - before_faq_in == 100
    assert after["totals"]["runs"] - before["totals"]["runs"] == 2

    g = agent_runs.graph_mermaid(agent_runs.visited_nodes(run))
    assert "class __start__,faq_agent,__end__ visited;" in g
