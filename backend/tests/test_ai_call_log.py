"""AI 호출 기록(공통 작업 8) — 원문 저장 원칙 · 실패/2순위 줄 · 가림 · 잘림 · 정리 · 관리자만."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agents import calllog, tracing
from app.agents.calllog import CallRecord, row_values
from app.service import chatbot
from tests.conftest import FakeDB, FakePool, row

DEMO = 999999
MEMBER = 123456

TERMS_ROWS = [
    row(31, "TERMS", "예금거래기본약관 · 제5조(예금자보호)", "예금자보호법에 따라 1인당 5천만원까지 보호됩니다.", 0.4),
    row(32, "TERMS", "예금거래기본약관 · 제6조(이자)", "이자는 약정 이율로 계산합니다.", 0.55),
]


@pytest.fixture
def v3():
    calllog.set_schema_v3(True)
    yield
    calllog.set_schema_v3(False)


def _call_rows(db) -> list[dict]:
    """가짜 DB 에 들어간 AI_LLM_CALL_LOG INSERT 를 칸 이름 → 값으로."""
    out = []
    for kind, sql, args in db.calls:
        if kind == "fetchval" and isinstance(sql, str) and 'INSERT INTO public."AI_LLM_CALL_LOG"' in sql:
            cols = re.findall(r'"([A-Z_]+)"', sql.split("VALUES")[0])[1:]  # 첫 번째는 표 이름
            out.append(dict(zip(cols, args)))
    return out


def _rec(**kw) -> CallRecord:
    base = dict(agent_id="faq_agent", provider="anthropic", model="claude-haiku-5-5", rank=1,
                system="너는 다온뱅크 상담원이야.", user="질문: 010-1234-5678 로 연락 주세요 a@b.com",
                output='{"answer": "네, 010-9999-8888 로 안내드릴게요"}', input_tokens=100, output_tokens=20)
    base.update(kw)
    return CallRecord(**base)


# ---------------------------------------------------------------------------
# 원문 정책 (단위)
# ---------------------------------------------------------------------------

def test_member_keeps_only_numbers_and_shape():
    v = row_values(_rec(raw_question="제 이름은 홍길동이고 계좌는 110-001-123456"), "member", None)
    assert v["RAW_TEXT_YN"] == "N" and v["OWNER_TYPE"] == "member"
    assert v["USER_PROMPT"] is None and v["RESPONSE_TEXT"] is None and v["RAW_QUESTION"] is None
    assert v["OUTPUT_JSON"] is None and v["SYSTEM_PROMPT"] is None
    shape = json.loads(v["TEXT_SHAPE"])
    assert shape["user_chars"] > 0 and shape["output_json_keys"] == ["answer"]
    assert v["PROMPT_TOKENS"] == 100 and v["SYSTEM_HASH"] == calllog.prompt_hash("너는 다온뱅크 상담원이야.")
    assert "홍길동" not in json.dumps({k: str(x) for k, x in v.items()}, ensure_ascii=False)


@pytest.mark.parametrize("owner", ["demo", "admin", "system"])
def test_raw_owners_keep_masked_text(owner):
    v = row_values(_rec(), owner, None)
    assert v["RAW_TEXT_YN"] == "Y"
    assert "1234-5678" not in v["USER_PROMPT"] and "010-****-****" in v["USER_PROMPT"]
    assert "a@b.com" not in v["USER_PROMPT"]
    assert "9999-8888" not in v["RESPONSE_TEXT"]
    assert json.loads(v["OUTPUT_JSON"]) == {"answer": "네, 010-****-**** 로 안내드릴게요"}


def test_truncated_over_cap(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "AI_CALL_TEXT_MAX_BYTES", 4096)
    v = row_values(_rec(user="가" * 5000), "demo", None)
    assert v["TRUNCATED_YN"] == "Y" and len(v["USER_PROMPT"].encode()) < 2100 and v["USER_PROMPT"].endswith("(잘림)")


def test_error_message_hides_keys_for_everyone():
    v = row_values(_rec(status="ERROR", error_kind="bad_key", output=None,
                        error_message="AuthenticationError: invalid key sk-ant-abcdef1234567890 Bearer eyJhbGciOiJIUzI1NiJ9"),
                   "member", None)
    assert "abcdef1234567890" not in v["ERROR_MESSAGE"] and "eyJhbGci" not in v["ERROR_MESSAGE"]
    assert v["ERROR_KIND"] == "bad_key" and v["STATUS_CD"] == "ERROR"


def test_error_codes_match_reference_names():
    assert calllog.ERROR_CODE["credit"] == "no_credit" and calllog.ERROR_CODE["rate_limit"] == "rate_limited"
    assert calllog.ERROR_CODE["not_found"] == "no_model" and calllog.ERROR_CODE["auth"] == "bad_key"
    assert calllog.ERROR_CODE["quota"] == "quota" and calllog.ERROR_CODE["timeout"] == "timeout"


def test_member_run_summary_is_shape_only():
    t = tracing.Trace(entry="chat", request="제 이름은 홍길동", user_type="member")
    st = t.add("tool", "search_knowledge", input="홍길동 계좌")
    st.done(["a", "b", "c"])
    assert t.summary_of(t.request) == "[글 9자]"
    assert st.input_summary == "[글 6자]" and st.output_summary == "[목록 3건]"
    demo = tracing.Trace(entry="chat", request="예금자 보호 한도", user_type="demo")
    assert demo.summary_of(demo.request) == "예금자 보호 한도"
    assert tracing.Trace(entry="chat").owner == "member"   # 모르면 원문을 남기지 않는 쪽
    assert tracing.Trace(entry="eval", content_owner="member", user_type="system").raw is False


# ---------------------------------------------------------------------------
# 채팅 흐름 — 1순위 실패 + 2순위 답 = 두 줄, 메시지는 성공 줄을 가리킴
# ---------------------------------------------------------------------------

async def _chat(tokens, cno, message):
    res = await chatbot.chat_send(cno, message, None, tokens, audience="USER")
    await asyncio.sleep(0)
    return res["assistant_message"]


async def test_fallback_writes_failed_and_second_rows(db, tokens, fake_llm, v3, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "k")

    def answer(system, user, provider, model):
        if provider == "anthropic":
            raise RuntimeError("Error code: 429 - Rate limit reached. Please try again in 21h59m19s.")
        return "두 번째 모델 답입니다."

    fake_llm.answer = answer
    db.search_rows = list(TERMS_ROWS)
    m = await _chat(tokens, MEMBER, "예금자보호 한도가 얼마인가요 제 번호 010-1234-5678")
    assert m["content"] == "두 번째 모델 답입니다." and m["run_id"]
    rows = _call_rows(db)
    assert len(rows) == 2
    ok = next(r for r in rows if r["STATUS_CD"] == "OK")
    bad = next(r for r in rows if r["STATUS_CD"] == "ERROR")
    assert (bad["PROVIDER"], bad["MODEL_RANK"], bad["ERROR_KIND"]) == ("anthropic", 1, "quota")
    assert (ok["PROVIDER"], ok["MODEL_RANK"], ok["PURPOSE_CD"]) == ("openai", 2, "CHATBOT_RAG")
    assert ok["RUN_ID"] == bad["RUN_ID"] and str(ok["RUN_ID"]) == m["run_id"]  # 같은 실행으로 묶임
    # 회원 → 원문 없음, 근거 메타·숫자만
    for r in rows:
        assert r["OWNER_TYPE"] == "member" and r["RAW_TEXT_YN"] == "N"
        assert r["USER_PROMPT"] is None and r["RAW_QUESTION"] is None and r["RESPONSE_TEXT"] is None
    assert json.loads(ok["RETRIEVED_CONTEXT"])[0]["faq_id"] == 31
    assert ok["PROMPT_TOKENS"] == 120 and ok["COST_USD"] is not None
    # 시스템 프롬프트는 버전으로
    assert db.sql_seen('INSERT INTO public."AI_PROMPT_TEXT"')
    # 메시지의 LLM_CALL_ID = 성공 줄
    ids = [args for kind, sql, args in db.calls
           if kind == "fetchval" and 'INSERT INTO public."AI_LLM_CALL_LOG"' in str(sql)]
    assert db.messages[-1][1][4] is not None and len(ids) == 2
    # 실행 요약에도 회원 질문 없음
    run_args = [c[2] for c in db.calls if c[0] == "execute" and 'INSERT INTO public."AI_AGENT_RUN"' in c[1]][0]
    assert run_args[7].startswith("[글") and "1234" not in run_args[7]


async def test_demo_chat_keeps_masked_raw_text(db, tokens, fake_llm, v3):
    db.search_rows = list(TERMS_ROWS)
    await _chat(tokens, DEMO, "예금자보호 한도가 얼마인가요 제 번호 010-1234-5678")
    (r,) = _call_rows(db)
    assert r["OWNER_TYPE"] == "demo" and r["RAW_TEXT_YN"] == "Y"
    assert "예금자보호 한도" in r["RAW_QUESTION"] and "1234-5678" not in r["RAW_QUESTION"]
    assert r["RESPONSE_TEXT"] == "가짜 LLM 답변입니다." and r["USER_PROMPT"].startswith("질문:")


async def test_without_v3_member_text_not_stored_in_old_columns(db, tokens, fake_llm):
    calllog.set_schema_v3(False)
    db.search_rows = list(TERMS_ROWS)
    await _chat(tokens, MEMBER, "예금자보호 한도가 얼마인가요")
    (args,) = db.llm_logs  # 예전 칸 배치: 7=USER_PROMPT 8=RAW_QUESTION 10=RESPONSE_TEXT 12=REWRITTEN
    assert args[7] is None and args[8] is None and args[10] is None and args[12] is None
    assert args[6]  # 시스템 프롬프트(우리 문구)는 남김


# ---------------------------------------------------------------------------
# 자동 작업 — 이상거래 설명: 실명은 LLM 에 보내지 않음, 회원 거래는 숫자만 / 데모는 원문
# ---------------------------------------------------------------------------

async def _explain(customer_no):
    from app.service.fds_llm_explain import explain

    return await explain(customer_no=customer_no, customer_name="홍길동", tx_time=datetime(2026, 1, 1, 3, 0),
                         amount_krw=5_000_000, counterpart_masked="110-***-****56", is_interbank=True,
                         fired_rules=["R_NIGHT"], rule_features={"zscore": 3.2, "avg": 100000}, ml_anomaly=0.8)


async def test_fds_explain_member_and_demo(db, fake_llm, v3):
    fake_llm.answer = "심야에 큰 금액이 이체됐어요."
    await _explain(MEMBER)
    system, user = fake_llm.calls[-1]
    assert "홍길동" not in user and "고객:" not in user
    (r,) = _call_rows(db)
    assert r["AGENT_ID"] == "fds_explain_agent" and r["OWNER_TYPE"] == "member" and r["USER_PROMPT"] is None
    db.calls.clear()
    await _explain(DEMO)
    (r,) = _call_rows(db)
    assert r["OWNER_TYPE"] == "demo" and "5,000,000원" in r["USER_PROMPT"] and r["PURPOSE_CD"] == "FDS_EXPLAIN"


async def test_answer_eval_follows_chat_owner(db, fake_llm, v3):
    from app.service.rag_evaluator import evaluate_rag

    fake_llm.answer = '{"score": 0.9}'
    await evaluate_rag(question="제 계좌 잔액이 궁금해요", retrieved_docs=[{"title": "t", "snippet": "s"}],
                       answer="a", content_owner="member")
    rows = _call_rows(db)
    assert len(rows) == 4 and all(r["OWNER_TYPE"] == "member" and r["USER_PROMPT"] is None for r in rows)
    assert all(json.loads(r["TEXT_SHAPE"])["output_json_keys"] == ["score"] for r in rows)


# ---------------------------------------------------------------------------
# 원문 정리
# ---------------------------------------------------------------------------

async def test_purge_clears_text_not_rows(monkeypatch, v3):
    from app.service import ai_call_purge

    tracing.set_schema_ok(True)
    db = FakeDB()
    out = await ai_call_purge.purge_once(FakePool(db), 30)
    tracing.set_schema_ok(None)
    sqls = [(c[1], c[2]) for c in db.calls if c[0] == "execute"]
    assert len(sqls) == 3 and all(args == (30,) for _, args in sqls)
    assert all("DELETE" not in s.upper() for s, _ in sqls)
    assert '"TEXT_PURGED_AT" = now()' in sqls[0][0] and '"USER_PROMPT" = NULL' in sqls[0][0]
    assert out["days"] == 30


def test_old_row_owner():
    from app.service.ai_call_purge import owner_of_old_row

    assert owner_of_old_row("ADMIN", "CUSTOMER:990001") == "admin"
    assert owner_of_old_row("USER", "CUSTOMER:999999") == "demo"
    assert owner_of_old_row("USER", "CUSTOMER:123456") == "member"
    assert owner_of_old_row(None, None) == "member"


# ---------------------------------------------------------------------------
# 관리자만 — 원문은 ADMIN 만, AUDIT 은 숫자만
# ---------------------------------------------------------------------------

def test_admin_only_routes():
    from app.api import admin_ai_calls
    from app.service.admin_auth import require_admin

    for r in admin_ai_calls.router.routes:
        assert any(d.call is require_admin for d in r.dependant.dependencies), r.path
        assert r.path.startswith("/admin/")


@pytest.mark.parametrize("level,raw", [("ADMIN", True), ("AUDIT", False)])
def test_raw_text_only_for_admin_level(monkeypatch, level, raw):
    from app.api import admin_ai_calls
    from app.service import admin_ai_calls as svc
    from app.service.admin_auth import CurrentAdmin, require_admin

    seen = {}

    async def fake_get(cid, *, can_view_raw):
        seen["raw"] = can_view_raw
        return {"llm_call_id": cid}

    monkeypatch.setattr(svc, "get_call", fake_get)
    app = FastAPI()
    app.include_router(admin_ai_calls.router, prefix="/api")
    app.dependency_overrides[require_admin] = lambda: CurrentAdmin("E1", "n", level, 1)
    assert TestClient(app).get("/api/admin/ai-calls/7").json() == {"llm_call_id": 7}
    assert seen["raw"] is raw


def test_list_disabled_without_migration(db):
    from app.api import admin_ai_calls
    from app.service.admin_auth import require_admin

    calllog.set_schema_v3(False)
    app = FastAPI()
    app.include_router(admin_ai_calls.router, prefix="/api")
    from app.service.admin_auth import CurrentAdmin

    app.dependency_overrides[require_admin] = lambda: CurrentAdmin("E1", "n", "ADMIN", 1)
    c = TestClient(app)
    assert c.get("/api/admin/ai-calls").json()["enabled"] is False
    assert c.get("/api/admin/ai-calls/jobs").json()["enabled"] is False
    assert c.get("/api/admin/ai-calls/1").status_code == 404
    assert c.get("/api/admin/ai-calls?owner_type=hacker").status_code == 422
