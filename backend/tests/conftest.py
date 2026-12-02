"""pytest 공통 픽스처 — DB·임베딩·LLM·Kafka 없이 챗봇 전체 흐름을 돌린다.

- DB: `app.db.pool` 전역을 FakePool 로 바꿔 끼운다. 모든 모듈이 `get_pool()` 로 이 값을 읽는다.
  SQL 은 부분 문자열로 구분해 정해 둔 결과를 돌려주고, 실행한 SQL·인자는 `conn.calls` 에 남는다.
- 임베딩: `chatbot._EMBED_MODEL` 을 0 벡터를 돌려주는 가짜로.
- LLM: `fake_llm` 픽스처. 답·usage·예외를 정하면 어댑터(제공사 호출 지점)가 그것을 돌려준다.
- Kafka: 프로듀서가 없으면 send_event 가 no-op 이라 따로 바꾸지 않는다.
"""

from __future__ import annotations

import os
import sys
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:1/test")
os.environ.setdefault("JWT_SECRET", "test-secret")
# 테스트는 실제 Phoenix 로 보내지 않는다.
os.environ.pop("PHOENIX_COLLECTOR_ENDPOINT", None)


class FakeConn:
    def __init__(self, db: "FakeDB") -> None:
        self.db = db

    # --- asyncpg 호환 메서드 ---
    async def fetchval(self, sql: str, *args):
        self.db.calls.append(("fetchval", sql, args))
        if 'SELECT "CUSTOMER_NO" FROM public."AI_CHATBOT_SESSION"' in sql:
            return self.db.session_owner
        if 'INSERT INTO public."AI_CHATBOT_SESSION"' in sql:
            self.db.next_session += 1
            return self.db.next_session
        if 'INSERT INTO public."AI_LLM_CALL_LOG"' in sql:
            self.db.next_llm_call += 1
            self.db.llm_logs.append(args)
            return self.db.next_llm_call
        if "information_schema" in sql:
            return self.db.schema_ok
        return None

    async def fetchrow(self, sql: str, *args):
        self.db.calls.append(("fetchrow", sql, args))
        if 'INSERT INTO public."AI_CHATBOT_MESSAGE"' in sql:
            self.db.next_message += 1
            self.db.messages.append((sql, args))
            return {"MESSAGE_ID": self.db.next_message, "CREATED_AT": datetime(2026, 1, 1, 9, 0, 0)}
        return None

    async def fetch(self, sql: str, *args):
        self.db.calls.append(("fetch", sql, args))
        if 'FROM public."AI_FAQ"' in sql and "<=>" in sql:
            return list(self.db.search_rows)
        if 'FROM public."PRODUCT"' in sql:
            return list(self.db.products)
        if 'FROM public."AI_FAQ"' in sql:
            return list(self.db.followup_rows)
        return []

    async def execute(self, sql: str, *args):
        self.db.calls.append(("execute", sql, args))
        return "OK"

    async def executemany(self, sql: str, rows):
        self.db.calls.append(("executemany", sql, list(rows)))

    def transaction(self, **kw):
        db = self.db

        @asynccontextmanager
        async def _tx():
            db.calls.append(("transaction", kw.get("readonly", False), ()))
            yield self

        return _tx()


class FakePool:
    def __init__(self, db: "FakeDB") -> None:
        self.db = db

    @asynccontextmanager
    async def _acq(self):
        yield FakeConn(self.db)

    def acquire(self):
        return self._acq()


class FakeDB:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.session_owner = None
        self.next_session = 100
        self.next_message = 1000
        self.next_llm_call = 0
        self.search_rows: list[dict] = []
        self.products: list[dict] = []
        self.followup_rows: list[dict] = []
        self.messages: list[tuple] = []
        self.llm_logs: list[tuple] = []
        self.evals: list[dict] = []
        self.schema_ok = 3  # information_schema 확인: 테이블·컬럼 3개 모두 있음

    def sql_seen(self, needle: str) -> bool:
        return any(needle in c[1] for c in self.calls if isinstance(c[1], str))


class _FakeEmbed:
    def encode(self, texts, normalize_embeddings=True):
        return [[0.0] * 768 for _ in texts]


@pytest.fixture
def db(monkeypatch):
    import app.db as appdb
    from app.service import chatbot, chatbot_cache

    from app.agents import tracing

    fdb = FakeDB()
    monkeypatch.setattr(appdb, "pool", FakePool(fdb))
    monkeypatch.setattr(chatbot, "_EMBED_MODEL", _FakeEmbed())
    chatbot_cache.clear_cache()
    tracing.set_schema_ok(True)  # 실행 기록도 가짜 DB 에 쓴다

    # 답변 평가(백그라운드 task)는 기록만 하고 돌리지 않는다 — 평가 에이전트는 test_agent_nodes 에서 따로 검사.
    async def _no_eval(**kw):
        fdb.evals.append(kw)

    monkeypatch.setattr(chatbot, "_evaluate_and_publish", _no_eval)
    yield fdb
    tracing.set_schema_ok(None)
    chatbot_cache.clear_cache()


class FakeLLM:
    """제공사 호출을 대신한다. answer=None 이면 빈 답, Exception 이면 그 예외를 던진다."""

    def __init__(self) -> None:
        self.answer: object = "가짜 LLM 답변입니다."
        self.prompt_tokens = 120
        self.completion_tokens = 30
        self.calls: list[tuple[str, str]] = []

    def chat_calls(self) -> list[tuple[str, str]]:
        """답변 평가(LLM 심판) 호출을 뺀 호출."""
        return [c for c in self.calls if not c[0].startswith("당신은 RAG")]


@pytest.fixture
def fake_llm(monkeypatch):
    from app.config import settings

    fl = FakeLLM()
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    monkeypatch.setattr(settings, "AI_DAILY_BUDGET_USD", None)
    from app.agents import budget, model_settings
    from app.agents.llm import clear_check_cache

    budget.reset_for_test(0)
    model_settings.set_for_test(None, [], table_ready=True)
    clear_check_cache()

    try:
        import app.agents.llm as agent_llm  # 전환 후: LangChain 채팅 모델을 가짜로
    except ImportError:
        agent_llm = None

    if agent_llm is not None:
        from tests.fakes import make_fake_chat_model

        def _build(provider, model, **kw):
            return make_fake_chat_model(fl, provider, model)

        monkeypatch.setattr(agent_llm, "build_chat_model", _build)
    else:  # 전환 전: httpx 제공사 호출 지점을 가짜로
        from app.service import llm as svc_llm

        async def _call(provider, system, user, max_tokens):
            fl.calls.append((system, user))
            if isinstance(fl.answer, Exception):
                svc_llm._LAST_USAGE = None
                raise fl.answer
            svc_llm._LAST_USAGE = {
                "provider": provider, "model_name": "fake-model",
                "prompt_tokens": fl.prompt_tokens, "completion_tokens": fl.completion_tokens,
                "total_tokens": fl.prompt_tokens + fl.completion_tokens,
            }
            return fl.answer

        monkeypatch.setattr(svc_llm, "_call", _call)
    return fl


@pytest.fixture
def tokens():
    from app.service.token import InMemoryTokenStore, TokenService

    return TokenService(InMemoryTokenStore())


def row(faq_id: int, category: str, question: str, answer: str, distance: float,
        audience: str = "USER", source_tag: str | None = None) -> dict:
    return {"FAQ_ID": faq_id, "CATEGORY": category, "QUESTION": question, "ANSWER": answer,
            "AUDIENCE_CD": audience, "SOURCE_TAG": source_tag, "distance": distance}
