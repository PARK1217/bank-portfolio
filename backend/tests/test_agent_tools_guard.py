"""도구 안전 검사 (기준 문서 2장) — 돈·심사·쓰기 함수가 도구가 될 수 없음을 코드로 확인.

① forbidden_tools 가 어떤 에이전트의 도구 목록에도 없다
② 도구 소스에 금지 함수 이름 · .commit( · 쓰기 SQL · execute( 가 없다
③ 읽기 전용 연결이 쓰기를 막는다 (래퍼 + PG 서버. PG 는 TEST_PG_DSN 이 있을 때)
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from app.agents import readonly
from app.agents.config import agents_config, forbidden_tools
from app.agents.readonly import ReadOnlyConn, ReadOnlyViolation, readonly_conn
from app.agents.tools import TOOLS, call_tool, tools_for

AGENTS_DIR = Path(readonly.__file__).resolve().parent
TOOL_SOURCES = [AGENTS_DIR / "tools.py", AGENTS_DIR / "retriever.py"]


def test_forbidden_list_is_meaningful():
    names = forbidden_tools()
    for must in ("execute_transfer", "predict_and_persist", "execute_loan", "create_auto_transfer",
                 "approve_draft", "insert_notification"):
        assert must in names


def test_1_forbidden_not_in_any_agent_tools():
    forbidden = set(forbidden_tools())
    assert not forbidden & set(TOOLS)
    for a in agents_config()["agents"]:
        assert not forbidden & set(a.get("tools") or []), a["id"]
        for t in tools_for(a["id"]):  # yaml 의 도구가 실제 등록된 도구인지
            assert t.name in TOOLS
            fn = getattr(t, "coroutine", None) or getattr(t, "func", None)
            assert fn is not None and fn.__name__ not in forbidden


def test_2_tool_sources_have_no_write_paths():
    forbidden = forbidden_tools()
    for p in TOOL_SOURCES:
        src = p.read_text(encoding="utf-8")
        code = re.sub(r'""".*?"""', "", src, flags=re.S)  # 독스트링 제외
        code = re.sub(r"#.*", "", code)
        for name in forbidden:
            assert not re.search(rf"\b{re.escape(name)}\b", code), f"{p.name}: {name}"
        assert ".commit(" not in code
        assert "execute(" not in code and "executemany(" not in code
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|TRUNCATE)\b", code), p.name
        assert "get_pool()" not in code, f"{p.name}: 도구는 readonly_conn 으로만 DB 에 닿아야 함"


class _Conn:
    def __init__(self):
        self.sent = []

    async def fetch(self, sql, *a):
        self.sent.append(sql)
        return []

    fetchrow = fetchval = fetch


@pytest.mark.parametrize("sql", [
    'INSERT INTO public."AI_FAQ" ("QUESTION") VALUES ($1)',
    'UPDATE public."ACCOUNT" SET "BALANCE" = 0',
    'DELETE FROM public."TRANSACTION"',
    'WITH x AS (INSERT INTO t VALUES (1) RETURNING 1) SELECT * FROM x',
    "  select 1; DROP TABLE t",
])
async def test_3_wrapper_blocks_writes(sql):
    c = _Conn()
    with pytest.raises(ReadOnlyViolation):
        await ReadOnlyConn(c).fetch(sql)
    assert c.sent == []  # 서버로 보내기 전에 막음


async def test_3_wrapper_allows_reads_and_has_no_execute():
    c = _Conn()
    rc = ReadOnlyConn(c)
    await rc.fetch('SELECT "QUESTION" FROM public."AI_FAQ" WHERE "CATEGORY" = \'UPDATE\'')
    await rc.fetchval("WITH a AS (SELECT 1) SELECT * FROM a")
    assert len(c.sent) == 2
    assert not hasattr(rc, "execute") and not hasattr(rc, "executemany")


async def test_3_readonly_conn_opens_readonly_transaction(db):
    async with readonly_conn() as rc:
        await rc.fetch("SELECT 1")
    assert ("transaction", True, ()) in db.calls


@pytest.mark.skipif(not os.getenv("TEST_PG_DSN"), reason="TEST_PG_DSN 없음 — PG 서버 검사는 통합 환경에서만")
async def test_3_postgres_rejects_write_in_readonly_transaction():
    import asyncpg

    conn = await asyncpg.connect(os.environ["TEST_PG_DSN"])
    try:
        with pytest.raises(asyncpg.exceptions.ReadOnlySQLTransactionError):
            async with conn.transaction(readonly=True):
                await conn.execute("CREATE TEMP TABLE agent_ro_probe (x int)")
    finally:
        await conn.close()


async def test_call_tool_rejects_tool_outside_agent_list(db):
    with pytest.raises(PermissionError):
        await call_tool("product_agent", "search_knowledge", {"query": "x"})


async def test_call_tool_records_tool_step(db):
    from app.agents.tracing import Trace, use_trace

    t = Trace(entry="chat")
    with use_trace(t):
        out = await call_tool("incident_agent", "get_safety_script", {})
    assert "1588-0098" in out["answer"]
    assert [(s.kind, s.name, s.agent_id) for s in t.steps] == [("tool", "get_safety_script", "incident_agent")]
