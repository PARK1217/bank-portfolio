"""실제 PG 에서 호출 기록 저장 → 「AI 호출 기록」 조회 SQL 을 끝까지 (TEST_PG_DSN 이 있을 때만).

가짜 DB 는 SQL 인자 형·별칭 오류를 못 잡는다(실제로 실행 id 필터에서 쓰지 않는 $1 이 남아 PG 오류가 났다).
기존 AI_LLM_CALL_LOG(db/03·26)가 있는 DB 에서만 돈다. db/30·31·32 의 IF NOT EXISTS 문장만 실행하고,
이 테스트가 넣은 행은 끝날 때 지운다.
"""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not os.getenv("TEST_PG_DSN"), reason="TEST_PG_DSN 없음")

DB = Path(__file__).resolve().parents[2] / "db"


@pytest.fixture
async def pg(monkeypatch):
    import asyncpg

    import app.db as appdb
    from app.agents import calllog, tracing

    if not (DB / "32_ai_call_log.sql").exists():
        pytest.skip("db/ 가 보이게 마운트해야 함")
    pool = await asyncpg.create_pool(os.environ["TEST_PG_DSN"], min_size=1, max_size=2)
    async with pool.acquire() as conn:
        has_log = await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns WHERE table_name = 'AI_LLM_CALL_LOG' "
            "AND column_name = 'RESPONSE_TEXT'")
        if not has_log:
            await pool.close()
            pytest.skip("기존 AI_LLM_CALL_LOG(db/26) 가 없는 빈 DB")
        for f in ("30_agent_trace.sql", "31_ai_settings.sql", "32_ai_call_log.sql"):
            for stmt in re.findall(r"^(?:ALTER TABLE|CREATE TABLE IF NOT EXISTS|CREATE INDEX IF NOT EXISTS).*?;",
                                   (DB / f).read_text(encoding="utf-8"), flags=re.S | re.M):
                await conn.execute(stmt)
    monkeypatch.setattr(appdb, "pool", pool)
    await tracing.check_schema(pool)
    assert tracing.trace_enabled() and calllog.schema_v3()
    runs: list[uuid.UUID] = []
    yield pool, runs
    async with pool.acquire() as conn:
        await conn.execute('DELETE FROM public."AI_LLM_CALL_LOG" WHERE "RUN_ID" = ANY($1::uuid[])', runs)
        await conn.execute('DELETE FROM public."AI_AGENT_RUN" WHERE "RUN_ID" = ANY($1::uuid[])', runs)
    tracing.set_schema_ok(None)
    tracing.set_schema_v2(False)
    calllog.set_schema_v3(False)
    await pool.close()


async def test_store_then_admin_queries(pg):
    from app.agents.calllog import CallRecord
    from app.agents.tracing import Trace
    from app.service import admin_ai_calls, ai_call_purge

    pool, runs = pg
    # 데모 채팅: 1순위 실패(quota) + 2순위 성공, 같은 실행
    t = Trace(entry="chat", request="예금자 보호 한도 010-1234-5678", user_type="demo", audience="USER")
    t.calls += [
        CallRecord(agent_id="faq_agent", provider="openai", model="gpt-6-luna", rank=1, system="pg-test 지시문 A",
                   user="질문: 예금자 보호 한도 010-1234-5678", status="ERROR", error_kind="quota",
                   error_message="RateLimitError: try again in 21h sk-abcdefghijklmnop", latency_ms=500),
        CallRecord(agent_id="faq_agent", provider="anthropic", model="claude-haiku-5-5", rank=2,
                   system="pg-test 지시문 A", user="질문: 예금자 보호 한도 010-1234-5678", output='{"answer": "5천만원"}',
                   input_tokens=100, output_tokens=20, latency_ms=900, raw_question="예금자 보호 한도 010-1234-5678",
                   retrieved_context_json='[{"faq_id": 31, "question": "약관", "distance": 0.4, "rank": 1}]',
                   audience="USER", created_by="CUSTOMER:999999"),
    ]
    t.close(status="ok", outcome="vector_llm", route="faq_agent")
    # 회원의 답변 평가(자동 작업): 원문 없음
    e = Trace(entry="eval", request="제 계좌 잔액", user_type="system", content_owner="member", parent_run_id=t.run_id)
    e.calls.append(CallRecord(agent_id="answer_eval_agent", provider="anthropic", model="claude-haiku-5-5", rank=1,
                              system="pg-test 채점 지시문", user="{\"question\": \"제 계좌 잔액\"}", output='{"score": 0.9}',
                              input_tokens=50, output_tokens=5))
    e.close(status="ok", outcome="scored", route="answer_eval_agent")
    runs += [t.run_id, e.run_id]
    assert await t.persist_alone(pool) and await e.persist_alone(pool)

    lst = await admin_ai_calls.list_calls(run_id=str(t.run_id))
    assert lst["total"] == 2
    ok = next(i for i in lst["items"] if i["status"] == "OK")
    bad = next(i for i in lst["items"] if i["status"] == "ERROR")
    assert ok["fallback"] and ok["model_rank"] == 2 and bad["error_kind"] == "quota"
    assert ok["owner_type"] == "demo" and ok["raw_text"] and ok["entry"] == "chat"

    d = await admin_ai_calls.get_call(ok["llm_call_id"], can_view_raw=True)
    assert "010-****-****" in d["raw_question"] and "1234-5678" not in d["user_prompt"]
    assert d["output_json"] == {"answer": "5천만원"} and d["system_prompt"]["text"] == "pg-test 지시문 A"
    assert d["system_prompt"]["uses"] >= 2 and len(d["siblings"]) == 2 and d["retrieved_context"][0]["faq_id"] == 31
    db_bad = await admin_ai_calls.get_call(bad["llm_call_id"], can_view_raw=True)
    assert "abcdefghijklmnop" not in db_bad["error_message"]
    hidden = await admin_ai_calls.get_call(ok["llm_call_id"], can_view_raw=False)
    assert hidden["user_prompt"] is None and hidden["raw_reason"] == "no_permission"

    (m,) = (await admin_ai_calls.list_calls(run_id=str(e.run_id)))["items"]
    md = await admin_ai_calls.get_call(m["llm_call_id"], can_view_raw=True)
    assert md["owner_type"] == "member" and md["user_prompt"] is None and md["raw_reason"] == "member"
    assert md["text_shape"]["output_json_keys"] == ["score"]

    # 필터 조합 SQL 이 모두 PG 에서 돈다
    for kw in ({"days": 1}, {"days": 1, "owner_type": "demo", "status": "error"}, {"auto": True},
               {"auto": False, "fallback": True}, {"agent_id": "faq_agent", "model": "claude-haiku-5-5"}):
        assert (await admin_ai_calls.list_calls(**kw))["enabled"] is True
    jobs = await admin_ai_calls.jobs(1)
    ev = next(j for j in jobs["jobs"] if j["key"] == "answer_eval_agent")
    assert ev["calls"] >= 1 and any(r["run_id"] == str(e.run_id) for r in ev["recent"])
    assert any(r["event_at"] for r in ev["recent"] if r["run_id"] == str(e.run_id))  # 부모 채팅 시각
    # 정리: 보관 기간 안이면 아무것도 비우지 않음(SQL 이 도는지만)
    out = await ai_call_purge.purge_once(pool, 3650)
    assert out["calls"] >= 0
