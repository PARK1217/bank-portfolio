"""기능 에이전트별 최소 테스트 — 채팅 밖 에이전트(이상거래 설명·FAQ 초안·답변 평가) 포함."""

from __future__ import annotations

import json
from datetime import datetime

from app.agents.config import agents_config, max_steps
from tests.conftest import row


def _runs(db):
    return [c[2] for c in db.calls if c[0] == "execute" and 'INSERT INTO public."AI_AGENT_RUN"' in c[1]]


def _steps(db):
    out = []
    for c in db.calls:
        if c[0] == "executemany" and "AI_AGENT_STEP" in c[1]:
            out.extend(c[2])
    return out


# --- 채팅 에이전트 -----------------------------------------------------------

async def test_product_agent_uses_list_products_tool(db, tokens, fake_llm):
    from app.service import chatbot

    db.products = [{"PRODUCT_ID": 401, "PRODUCT_NAME": "다온 신용대출"}]
    m = (await chatbot.chat_send(999999, "대출 추천해줘", None, tokens))["assistant_message"]
    assert m["route"] == "product_agent" and m["intent"] == "RECOMMEND"
    steps = _steps(db)
    tool = [s for s in steps if s[4] == "tool"]
    assert [(s[5], s[6]) for s in tool] == [("list_products", "product_agent")]
    assert ("transaction", True, ()) in db.calls  # 도구는 읽기 전용 트랜잭션으로 조회
    assert fake_llm.calls == []


async def test_incident_agent_fixed_script_no_llm(db, tokens, fake_llm):
    from app.service import chatbot

    m = (await chatbot.chat_send(999999, "보이스피싱 당한 것 같아요", None, tokens))["assistant_message"]
    assert m["route"] == "incident_agent" and m["intent"] == "SAFETY"
    assert fake_llm.calls == []
    assert _runs(db)[0][9] == "handoff"


async def test_faq_agent_steps_within_max_steps(db, tokens, fake_llm):
    from app.service import chatbot

    db.search_rows = [row(31, "TERMS", "약관 · 제5조", "본문", 0.4)]
    await chatbot.chat_send(999999, "예금 약관 질문", None, tokens)
    counted = [s for s in _steps(db) if s[6] == "faq_agent" and s[4] in ("tool", "llm")]
    assert 0 < len(counted) <= max_steps("faq_agent")


# --- 이상거래 설명 에이전트 ----------------------------------------------------

async def _explain(**kw):
    from app.service.fds_llm_explain import explain

    base = dict(customer_name="홍길동", tx_time=datetime(2026, 1, 1, 3, 0), amount_krw=5_000_000,
                counterpart_masked="110-***-****56", is_interbank=True, fired_rules=["R_NIGHT", "R_AMOUNT"],
                rule_features={"zscore": 3.2, "avg": 100000}, ml_anomaly=0.8)
    base.update(kw)
    return await explain(**base)


async def test_fds_explain_agent_llm(db, fake_llm):
    fake_llm.answer = "심야 시간대에 평소보다 큰 금액이 이체됐어요."
    text = await _explain()
    assert text == "심야 시간대에 평소보다 큰 금액이 이체됐어요."
    system, user = fake_llm.calls[0]
    assert "R_NIGHT" not in user  # 규칙 코드는 LLM 에 넘기지 않음
    run = _runs(db)[0]
    assert run[3] == "fds" and run[9] == "ok" and run[10] == "explained"
    assert "홍길동" not in (run[7] or "")  # 실행 기록 요약에 고객 이름 없음
    kinds = [(s[4], s[5]) for s in _steps(db)]
    assert ("tool", "get_rule_descriptions") in kinds and any(k == "llm" for k, _ in kinds)


async def test_fds_explain_agent_fallback(db, fake_llm):
    from app.service.fds_rules import RULES_META

    fake_llm.answer = None
    text = await _explain()
    assert text == " / ".join(RULES_META.get(r, ("?", 0))[0] for r in ["R_NIGHT", "R_AMOUNT"])
    assert _runs(db)[0][10] == "fallback_rules"


async def test_fds_explain_no_rules_skips_agent(db, fake_llm):
    assert await _explain(fired_rules=[]) == ""
    assert _runs(db) == [] and fake_llm.calls == []


# --- FAQ 초안 에이전트 ---------------------------------------------------------

async def test_faq_draft_agent(db, fake_llm):
    from app.service.admin_faq_draft import generate_draft

    fake_llm.answer = '초안: {"category": "TRANSFER", "question": "해외 송금 한도는?", "answer": "담당 부서에 확인이 필요합니다."}'
    d = await generate_draft(questions=["해외송금 한도 얼마?"], audience_cd="USER")
    assert d == {"category": "TRANSFER", "question": "해외 송금 한도는?", "answer": "담당 부서에 확인이 필요합니다."}
    run = _runs(db)[0]
    assert run[3] == "admin" and run[10] == "draft"


async def test_faq_draft_agent_bad_json(db, fake_llm):
    from app.service.admin_faq_draft import generate_draft

    fake_llm.answer = "JSON 아님"
    assert await generate_draft(questions=["q"], audience_cd="ADMIN") is None
    assert _runs(db)[0][9] == "error"


# --- 답변 평가 에이전트 --------------------------------------------------------

async def test_answer_eval_agent_four_scores_and_parent(db, fake_llm):
    import uuid

    from app.service.rag_evaluator import evaluate_rag

    fake_llm.answer = json.dumps({"score": 0.87})
    parent = uuid.uuid4()
    scores = await evaluate_rag("질문", [{"title": "t", "snippet": "s", "score": 0.7}], "답", parent_run_id=parent)
    assert scores == {"faithfulness": 0.87, "answer_relevancy": 0.87, "context_precision": 0.87, "context_recall": 0.87}
    assert len(fake_llm.calls) == 4
    run = _runs(db)[0]
    assert run[3] == "eval" and run[1] == parent and run[10] == "scored"
    assert len([s for s in _steps(db) if s[4] == "llm"]) == 4


def test_every_agent_has_required_fields():
    for a in agents_config()["agents"]:
        for k in ("id", "name", "role", "model_level", "mode", "tools", "stop_when", "max_steps"):
            assert k in a, (a["id"], k)
        assert a["mode"] == "fixed_tools"  # 작은 모델·HF 가 체인에 있어 도구 호출 루프는 쓰지 않음
