"""공통 LLM 어댑터 · 모델 순서 · 시험 호출 · 하루 상한 · 비용(달러) 테스트 (키 없이 가짜 채팅 모델)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.agents import budget, model_settings
from app.agents import llm as agent_llm
from app.agents.budget import BudgetReached
from app.agents.tracing import Trace, cost_usd, summarize, use_trace
from app.config import Settings, settings


def test_models_for_defaults_follow_provider_order(fake_llm, monkeypatch):
    # 키가 OpenAI 하나뿐이면 OpenAI 기본 모델만
    assert agent_llm.models_for("faq_agent") == [("openai", "gpt-6-luna")]
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "k")
    # 저장한 설정이 없으면 1순위 claude-haiku-5-5, 2순위 gpt-6-luna (2026-12-02 결정)
    assert agent_llm.models_for("faq_agent") == [("anthropic", "claude-haiku-5-5"), ("openai", "gpt-6-luna")]


def test_models_for_uses_admin_chain_per_level(fake_llm, monkeypatch):
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "k")
    model_settings.set_for_test({"balanced": [{"provider": "anthropic", "model": "claude-sonnet-5-5"},
                                              {"provider": "openai", "model": "gpt-6.2-sol"}]})
    # balanced(faq_agent): 관리자 1·2순위 → 나머지 기본 모델이 대체
    assert agent_llm.models_for("faq_agent") == [
        ("anthropic", "claude-sonnet-5-5"), ("openai", "gpt-6.2-sol"),
        ("anthropic", "claude-haiku-5-5"), ("openai", "gpt-6-luna")]
    # fast(router·answer_eval_agent): 저장한 것이 없으면 기본 순서
    assert agent_llm.models_for("answer_eval_agent") == [("anthropic", "claude-haiku-5-5"), ("openai", "gpt-6-luna")]


def test_chain_skips_provider_without_key(fake_llm):
    model_settings.set_for_test({"balanced": [{"provider": "anthropic", "model": "claude-sonnet-5-5"}]})
    assert agent_llm.models_for("faq_agent") == [("openai", "gpt-6-luna")]


def test_requested_model_is_the_only_try(fake_llm, monkeypatch):
    assert agent_llm.models_for("faq_agent", ("openai", "gpt-6.2-sol")) == [("openai", "gpt-6.2-sol")]
    assert agent_llm.models_for("faq_agent", ("anthropic", "claude-haiku-5-5")) == []  # 키 없음


def test_no_key_means_not_configured(monkeypatch):
    for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setattr(settings, k, "")
    assert agent_llm.provider_order() == [] and not agent_llm.is_configured()


def test_parse_chains_validation():
    ok = model_settings.parse_chains({"fast": [{"provider": "openai", "model": "gpt-6-luna"}]})
    assert ok == {"fast": [{"provider": "openai", "model": "gpt-6-luna"}]}
    assert isinstance(model_settings.parse_chains({"fast": [{"provider": "groq", "model": "x"}]}), str)
    assert isinstance(model_settings.parse_chains({"top": []}), str)
    assert isinstance(model_settings.parse_chains({"fast": [{"provider": "openai", "model": "a b"}]}), str)


async def test_first_fails_then_second_answers(fake_llm, monkeypatch):
    """1순위 실패 → 2순위로 넘어가고, 시도마다 실행 기록 단계가 남는다."""
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "k")

    def answer(system, user, provider, model):
        if provider == "anthropic":
            raise RuntimeError("Error code: 429 - rate limit")
        return "두 번째 제공사 답"

    fake_llm.answer = answer
    trace = Trace(entry="chat", request="q")
    with use_trace(trace):
        res = await agent_llm.ainvoke_llm("faq_agent", "sys", "user", max_tokens=50)
    assert res.text == "두 번째 제공사 답" and res.provider == "openai"
    assert res.prompt_tokens == 120 and res.completion_tokens == 30  # 응답 usage 그대로
    assert [a["ok"] for a in res.attempts] == [False, True]
    assert res.attempts[0]["kind"] == "rate_limit"
    llm_steps = [s for s in trace.steps if s.kind == "llm"]
    assert [(s.provider, s.model) for s in llm_steps] == [
        ("anthropic", "claude-haiku-5-5"), ("openai", "gpt-6-luna")]
    assert llm_steps[0].error and "429" in llm_steps[0].error
    assert llm_steps[1].input_tokens == 120 and llm_steps[1].output_tokens == 30
    assert llm_steps[1].cost_usd == cost_usd("openai", "gpt-6-luna", 120, 30)
    assert trace.total_input_tokens == 120
    assert trace.steps_of("faq_agent") == 1  # 제공사 시도는 단계 수(max_steps)에 1번만 셈


async def test_all_fail_returns_none_or_raises(fake_llm):
    fake_llm.answer = None
    assert await agent_llm.ainvoke_llm("faq_agent", "s", "u") is None
    with pytest.raises(agent_llm.ModelFailed) as ei:
        await agent_llm.ainvoke_llm("faq_agent", "s", "u", raise_on_fail=True)
    assert ei.value.attempts and not ei.value.attempts[0]["ok"]


async def test_budget_reached_stops_before_call(fake_llm, monkeypatch):
    monkeypatch.setattr(settings, "AI_DAILY_BUDGET_USD", 1.0)
    budget.reset_for_test(1.0)
    with pytest.raises(BudgetReached):
        await agent_llm.ainvoke_llm("faq_agent", "s", "u")
    assert fake_llm.calls == []  # 부르지 않음
    budget.reset_for_test(0.5)
    assert (await agent_llm.ainvoke_llm("faq_agent", "s", "u")).text
    # 상한 없음(None) 이면 검사하지 않음
    monkeypatch.setattr(settings, "AI_DAILY_BUDGET_USD", None)
    budget.reset_for_test(999)
    assert (await agent_llm.ainvoke_llm("faq_agent", "s", "u")).text


async def test_budget_counts_spend_right_after_call(fake_llm, monkeypatch):
    """콜백이 호출 직후 금액을 더해, 저장 전에도 상한이 바로 걸린다."""
    monkeypatch.setattr(settings, "AI_DAILY_BUDGET_USD", 0.00001)
    budget.reset_for_test(0)
    fake_llm.prompt_tokens, fake_llm.completion_tokens = 1_000_000, 0  # gpt-6-luna 입력 $0.10
    with use_trace(Trace(entry="chat", request="q")):
        assert (await agent_llm.ainvoke_llm("faq_agent", "s", "u")).text
        with pytest.raises(BudgetReached):
            await agent_llm.ainvoke_llm("faq_agent", "s", "u")
    st = await budget.status(None)
    assert st["reached"] and st["spent_usd"] == pytest.approx(0.10)


async def test_chat_completion_facade(fake_llm, monkeypatch):
    from app.service.llm import chat_completion

    fake_llm.answer = "겉모습 답"
    assert await chat_completion("s", "u", max_tokens=10, agent_id="fds_explain_agent") == "겉모습 답"
    # 상한에 닿으면 예외 대신 None (이상거래 설명은 규칙 설명으로 대체)
    monkeypatch.setattr(settings, "AI_DAILY_BUDGET_USD", 1.0)
    budget.reset_for_test(5)
    assert await chat_completion("s", "u", max_tokens=10, agent_id="fds_explain_agent") is None


def test_cost_usd_from_price_table():
    assert cost_usd("openai", "gpt-6-luna", 1_000_000, 1_000_000) == Decimal("0.60000000")
    assert cost_usd("anthropic", "claude-sonnet-5-5", 1000, 100) == Decimal("0.00300000")
    assert cost_usd("openai", "no-such-model", 10, 10) is None  # 단가 없음 → 단가 확인 필요


def test_empty_number_env_is_none(monkeypatch):
    monkeypatch.setenv("USD_KRW_RATE", "")
    monkeypatch.setenv("AI_DAILY_BUDGET_USD", "")
    s = Settings()
    assert s.USD_KRW_RATE is None and s.AI_DAILY_BUDGET_USD is None


def test_settings_admins_parsed(monkeypatch):
    monkeypatch.setenv("AI_SETTINGS_ADMINS", " E1001, E2002 ,,")
    assert Settings().settings_admins == {"E1001", "E2002"}


# --- 시험 호출(키·크레딧·모델 이름) -------------------------------------------------

class _Err(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status_code = status


@pytest.mark.parametrize("err,kind", [
    (_Err("Incorrect API key provided: sk-abc123456789", 401), "auth"),
    (_Err("You exceeded your current quota, please check your plan and billing details", 429), "credit"),
    (_Err("Your credit balance is too low to access the Anthropic API", 400), "credit"),
    (_Err("The model `gpt-9` does not exist or you do not have access to it.", 404), "not_found"),
    (_Err("Rate limit reached for requests", 429), "rate_limit"),
    # 몰림 제한 안내문의 결제 페이지 주소만으로 '크레딧 없음'이 되면 안 됨
    (_Err("Rate limit reached for gpt-6-luna on tokens per min. "
          "Add a payment method at https://platform.openai.com/account/billing", 429), "rate_limit"),
    # 몇 시간 뒤에나 풀리는 한도(무결제 등급 하루 토큰) → 한도 소진, 바로 다음 모델
    (_Err("Rate limit reached for gpt-6-luna on tokens per min (TPM): Limit 100000, Used 99670. "
          "Please try again in 21h59m19.68s. Add a payment method at https://platform.openai.com/account/billing", 429),
     "quota"),
    (_Err("Rate limit reached. Please try again in 1m30s.", 429), "rate_limit"),
    (TimeoutError("timed out"), "timeout"),
    (_Err("internal server error", 500), "error"),
])
def test_classify_error(err, kind):
    assert agent_llm.classify_error(err) == kind


async def test_check_model_statuses_and_cache(fake_llm, monkeypatch):
    r = await agent_llm.check_model("anthropic", "claude-haiku-5-5")
    assert r["kind"] == "no_key" and not r["ok"] and r["reason"] == "서버에 이 회사 키가 없음"
    assert agent_llm.cached_check("anthropic", "claude-haiku-5-5") is None  # 키 문제는 기억하지 않음

    fake_llm.answer = "ok"
    r = await agent_llm.check_model("openai", "gpt-6-luna")
    assert r["ok"] and r["kind"] == "ok" and r["reason"] == "사용 가능"
    n = len(fake_llm.calls)
    assert (await agent_llm.check_model("openai", "gpt-6-luna"))["ok"] and len(fake_llm.calls) == n  # 10분 기억

    fake_llm.answer = _Err("Incorrect API key provided: sk-proj-SECRETVALUE1234", 401)
    r = await agent_llm.check_model("openai", "gpt-6-luna", force=True)
    assert r["kind"] == "auth" and "SECRETVALUE" not in str(r)  # 키 모양은 지워서 돌려준다

    fake_llm.answer = ""
    assert (await agent_llm.check_model("openai", "gpt-6.2-sol"))["kind"] == "empty"


def test_summary_masks_personal_data():
    s = summarize("제 계좌 110-001-123456, 전화 010-1234-5678, 주민 900101-1234567, a@b.com, Bearer abc.def")
    assert "123456" not in s and "5678" not in s and "1234567" not in s and "a@b.com" not in s and "abc.def" not in s
    assert len(summarize("가" * 500)) == 200


def test_build_chat_model_effort_only_when_supported(monkeypatch):
    """실제 LangChain 객체로 요청 본문을 만들어 본다(호출 없음). 키 값은 가짜."""
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "x")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "x")
    monkeypatch.setattr(settings, "LLM_REASONING_EFFORT", "low")
    p = agent_llm.build_chat_model("openai", "gpt-6-luna", max_tokens=400)._get_request_payload([("human", "hi")])
    assert p["reasoning_effort"] == "low" and p["max_completion_tokens"] == 4000 and "temperature" not in p
    p = agent_llm.build_chat_model("anthropic", "claude-sonnet-5-5")._get_request_payload([("human", "hi")])
    assert p["output_config"] == {"effort": "low"} and p["max_tokens"] == 4000 and "temperature" not in p
    p = agent_llm.build_chat_model("anthropic", "claude-haiku-5-5")._get_request_payload([("human", "hi")])
    assert "output_config" not in p  # 이 모델은 effort 를 받지 않음
    with pytest.raises(ValueError):
        agent_llm.build_chat_model("groq", "x")
