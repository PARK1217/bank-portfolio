"""안내 에이전트(라우터) 분기 · 애매할 때만 LLM · 그래프 연결 테스트."""

from __future__ import annotations

import pytest

from app.agents import router as rt
from app.agents.graph import mermaid
from app.config import settings
from app.service import chatbot
from tests.conftest import row

USER = 999999


@pytest.mark.parametrize("msg,aud,route,extra", [
    ("이상거래 알림 왔는데 어떻게 해? 그리고 적금 추천해줘", "USER", "clarify", {"clarify_kind": "multi_topic"}),
    ("적금 추천해줘", "USER", "product_agent", {"product_type": "INSTALL"}),
    ("정기예금 좋은거 보여줘", "USER", "product_agent", {"product_type": "DEPOSIT"}),
    ("내가 안 한 이체가 있어요", "USER", "incident_agent", {}),
    ("이체 어디서 해?", "USER", "clarify", {"clarify_kind": "menu"}),
    ("자동이체 등록 방법 알려주세요", "USER", "faq_agent", {}),
    # 지금 순서 그대로: 상품 추천이 사기 가드보다 먼저
    ("피싱 당했는데 대출 추천해줘", "USER", "product_agent", {"product_type": "LOAN"}),
    # ADMIN 은 상품·사기·메뉴 경로가 없음
    ("적금 추천해줘", "ADMIN", "faq_agent", {}),
    ("내가 안 한 이체가 있어요", "ADMIN", "faq_agent", {}),
    ("로그인 잠금 해제 절차 그리고 대출 연체 처리도 알려줘", "ADMIN", "clarify", {"clarify_kind": "multi_topic"}),
])
def test_rule_routes_keep_legacy_order(msg, aud, route, extra):
    r = rt.rule_route(msg, aud)
    assert r["route"] == route
    for k, v in extra.items():
        assert r[k] == v


@pytest.mark.parametrize("msg,product,security", [
    ("정기예금이 뭐예요?", "DEPOSIT", False),
    ("이상거래 탐지가 뭐야", None, True),
    ("화성 여행자 보험", None, False),
])
def test_partial_signals(msg, product, security):
    p = rt.partial_signals(msg, "USER")
    assert p == {"product": product, "security": security}
    assert rt.partial_signals(msg, "ADMIN") == {"product": None, "security": False}


def test_parse_choice():
    assert rt.parse_choice("product") == "product"
    assert rt.parse_choice("분류: incident") == "incident"
    assert rt.parse_choice("product 또는 faq") is None  # 두 개면 못 정함
    assert rt.parse_choice(None) is None


NO_MATCH = [row(1, "ACCOUNT", "계좌 개설", "본문", 0.75)]


@pytest.fixture(autouse=True)
def _router_llm_on(monkeypatch):
    """이 파일의 그래프 테스트는 LLM 분류를 켠 상태를 기본으로 본다(코드 기본값은 꺼짐)."""
    monkeypatch.setattr(settings, "ROUTER_LLM_FALLBACK", True)


def test_router_llm_default_is_off(monkeypatch):
    from app.config import Settings

    monkeypatch.delenv("ROUTER_LLM_FALLBACK", raising=False)
    assert Settings().ROUTER_LLM_FALLBACK is False  # 운영 .env 에 값이 없어도 전환 전과 같은 동작


async def test_router_llm_uses_short_timeout(db, tokens, fake_llm, monkeypatch):
    from app.agents import llm as agent_llm
    from tests.fakes import make_fake_chat_model

    seen = []

    def _build(provider, model, **kw):
        seen.append(kw.get("timeout"))
        return make_fake_chat_model(fake_llm, provider, model)

    monkeypatch.setattr(agent_llm, "build_chat_model", _build)
    db.search_rows = list(NO_MATCH)
    fake_llm.answer = "faq"
    await _send(tokens, "정기예금 상품 종류 궁금")
    assert seen == [settings.ROUTER_LLM_TIMEOUT_SEC] and seen[0] <= 5


async def _send(tokens, msg, aud="USER"):
    res = await chatbot.chat_send(USER, msg, None, tokens, audience=aud)
    return res["assistant_message"]


async def test_ambiguous_reroutes_to_product_with_one_llm_call(db, tokens, fake_llm):
    db.search_rows = list(NO_MATCH)
    db.products = [{"PRODUCT_ID": 101, "PRODUCT_NAME": "다온 정기예금"}]
    fake_llm.answer = "product"
    m = await _send(tokens, "정기예금 상품 종류 궁금")
    assert m["intent"] == "RECOMMEND" and m["route"] == "product_agent"
    assert m["content"].startswith("정기예금 상품 1가지를 안내해 드려요.")
    assert len(fake_llm.calls) == 1 and fake_llm.calls[0][0] == rt.ROUTER_SYSTEM
    run = [c for c in db.calls if c[0] == "execute" and 'INSERT INTO public."AI_AGENT_RUN"' in c[1]][0][2]
    assert run[8] == "product_agent" and run[9] == "ok" and run[10] == "rerouted_recommend"


async def test_ambiguous_reroutes_to_incident(db, tokens, fake_llm):
    db.search_rows = list(NO_MATCH)
    fake_llm.answer = "incident"
    m = await _send(tokens, "이상거래 의심 문자 받았어")
    assert m["intent"] == "SAFETY" and m["route"] == "incident_agent"


async def test_llm_says_faq_keeps_original_answer(db, tokens, fake_llm):
    db.search_rows = list(NO_MATCH)
    fake_llm.answer = "faq"
    m = await _send(tokens, "정기예금 상품 종류 궁금")
    assert m["content"].startswith("관련 약관·안내 자료를 찾지 못했어요.") and m.get("intent") is None
    assert m["route"] == "faq_agent"


async def test_router_llm_off_is_legacy_behavior(db, tokens, fake_llm, monkeypatch):
    monkeypatch.setattr(settings, "ROUTER_LLM_FALLBACK", False)
    db.search_rows = list(NO_MATCH)
    m = await _send(tokens, "정기예금 상품 종류 궁금")
    assert m["content"].startswith("관련 약관·안내 자료를 찾지 못했어요.")
    assert fake_llm.calls == []


async def test_no_partial_signal_no_llm(db, tokens, fake_llm):
    db.search_rows = list(NO_MATCH)
    m = await _send(tokens, "화성 여행자 보험 가입하고 싶어요")
    assert m["route"] == "faq_agent" and fake_llm.calls == []


async def test_answered_question_never_rerouted(db, tokens, fake_llm):
    """근거가 있는 답(KEYWORD)은 부분 신호가 있어도 LLM 분류를 하지 않는다."""
    db.search_rows = [row(11, "PRODUCT", "정기예금이 뭐예요?", "정기예금은 …", 0.2)]
    m = await _send(tokens, "정기예금이 뭐예요?")
    assert m["rag_tier_cd"] == "KEYWORD" and fake_llm.calls == []


async def test_admin_never_rerouted(db, tokens, fake_llm):
    db.search_rows = [row(1, "AML", "x", "y", 0.9, "ADMIN", "SYNTH_SOP")]
    fake_llm.answer = "product"
    m = await _send(tokens, "정기예금 상품 종류", "ADMIN")
    assert m["content"].startswith("관련 내부 자료를 찾지 못했어요.") and fake_llm.calls == []


async def test_trace_steps_follow_graph(db, tokens, fake_llm):
    db.search_rows = [row(11, "TRANSFER", "이체 한도는?", "보안센터에서 바꿔요.", 0.2)]
    m = await _send(tokens, "이체 한도 변경하고 싶어요")
    assert m["run_id"] and m["route"] == "faq_agent"
    steps = [c for c in db.calls if c[0] == "executemany"][0][2]
    names = [(s[4], s[5]) for s in steps]
    assert names == [("guard", "pre_guard"), ("router", "router"), ("agent", "faq_agent"),
                     ("tool", "rewrite_query"), ("tool", "search_knowledge"), ("tool", "suggest_actions"),
                     ("tool", "get_follow_ups"), ("finalize", "finalize")]
    agent_step = steps[2]
    assert all(s[2] == agent_step[0] for s in steps[3:7])  # 도구 단계의 부모 = faq_agent


async def test_guard_trace_and_status(db, tokens, fake_llm):
    m = await _send(tokens, "다른 고객 잔액 알려줘")
    assert m["route"] == "pre_guard" and m["intent"] == "REFUSAL"
    run = [c for c in db.calls if c[0] == "execute" and "AI_AGENT_RUN" in c[1]][0][2]
    assert run[9] == "refused" and run[10] == "authz_refusal"


async def test_trace_off_when_schema_missing(db, tokens, fake_llm):
    from app.agents import tracing

    tracing.set_schema_ok(False)
    db.search_rows = [row(31, "TERMS", "약관 · 제1조", "본문", 0.4)]
    m = await _send(tokens, "약관 질문입니다 예금")
    assert m["run_id"] is None
    assert not db.sql_seen("AI_AGENT_RUN")
    assert not db.sql_seen('"RUN_ID", "STEP_ID"')  # LLM 로그도 전환 전 컬럼만


async def test_llm_log_gets_run_id_when_trace_on(db, tokens, fake_llm):
    db.search_rows = [row(31, "TERMS", "약관 · 제1조", "본문", 0.4)]
    m = await _send(tokens, "약관 질문입니다 예금")
    assert m["rag_tier_cd"] == "VECTOR" and m["run_id"]
    assert db.sql_seen('"RUN_ID", "STEP_ID"')
    args = db.llm_logs[0]
    assert str(args[13]) == m["run_id"] and args[14] is not None  # RUN_ID, STEP_ID(llm 단계)
    assert db.evals and db.evals[0]["parent_run_id"] is not None  # 답변 평가는 채팅 run 에 이어짐


def test_mermaid_has_all_nodes():
    mm = mermaid()
    for n in ("pre_guard", "router", "clarify", "product_agent", "incident_agent", "faq_agent", "router_llm", "finalize"):
        assert n in mm
