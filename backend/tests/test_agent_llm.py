"""공통 LLM 어댑터 · 기록 콜백 · 비용 테스트 (키 없이 가짜 채팅 모델)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.agents import llm as agent_llm
from app.agents.tracing import Trace, cost_krw, summarize, use_trace
from app.config import Settings, settings



def test_models_for_defaults_follow_provider_order(fake_llm, monkeypatch):
    monkeypatch.setattr(settings, "MISTRAL_API_KEY", "k")
    monkeypatch.setattr(settings, "LLM_PROVIDER", "mistral")
    assert agent_llm.models_for("faq_agent") == [
        ("mistral", "ministral-8b-latest"), ("groq", "openai/gpt-oss-20b")]


def test_models_for_level_list_format(fake_llm, monkeypatch):
    monkeypatch.setattr(settings, "HUGGINGFACE_API_KEY", "k")
    monkeypatch.setattr(settings, "AGENT_MODEL_FAST", "huggingface:meta-llama/Llama-3.1-8B-Instruct,groq:qwen/qwen3.8-27b")
    assert agent_llm.models_for("router") == [
        ("huggingface", "meta-llama/Llama-3.1-8B-Instruct"), ("groq", "qwen/qwen3.8-27b")]
    # 이름만 쓰면 체인의 모든 제공사에 같은 이름
    monkeypatch.setattr(settings, "AGENT_MODEL_BALANCED", "some-model")
    assert agent_llm.models_for("faq_agent") == [("groq", "some-model"), ("huggingface", "some-model")]


def test_no_key_means_not_configured(monkeypatch):
    for k in ("GROQ_API_KEY", "MISTRAL_API_KEY", "HUGGINGFACE_API_KEY"):
        monkeypatch.setattr(settings, k, "")
    assert agent_llm.provider_order() == [] and not agent_llm.is_configured()


async def test_fallback_chain_and_usage_recorded(fake_llm, monkeypatch):
    monkeypatch.setattr(settings, "MISTRAL_API_KEY", "k")

    def answer(system, user, provider, model):
        if provider == "groq":
            raise RuntimeError("429 rate limit")
        return "두 번째 제공사 답"

    fake_llm.answer = answer
    trace = Trace(entry="chat", request="q")
    with use_trace(trace):
        res = await agent_llm.ainvoke_llm("faq_agent", "sys", "user", max_tokens=50)
    assert res.text == "두 번째 제공사 답" and res.provider == "mistral"
    assert res.prompt_tokens == 120 and res.completion_tokens == 30  # 응답 usage 그대로
    assert [a["ok"] for a in res.attempts] == [False, True]
    llm_steps = [s for s in trace.steps if s.kind == "llm"]
    assert [(s.provider, s.model) for s in llm_steps] == [
        ("groq", "openai/gpt-oss-20b"), ("mistral", "ministral-8b-latest")]
    assert llm_steps[0].error and "429" in llm_steps[0].error
    assert llm_steps[1].input_tokens == 120 and llm_steps[1].output_tokens == 30
    assert trace.total_input_tokens == 120
    assert trace.steps_of("faq_agent") == 1  # 제공사 시도는 단계 수(max_steps)에 1번만 셈


async def test_all_fail_returns_none(fake_llm):
    fake_llm.answer = None
    assert await agent_llm.ainvoke_llm("faq_agent", "s", "u") is None


async def test_chat_completion_facade(fake_llm):
    from app.service.llm import chat_completion

    fake_llm.answer = "겉모습 답"
    assert await chat_completion("s", "u", max_tokens=10, agent_id="fds_explain_agent") == "겉모습 답"


def test_cost_needs_price_and_rate(monkeypatch):
    monkeypatch.setattr(settings, "USD_KRW_RATE", None)
    assert cost_krw("groq", "openai/gpt-oss-20b", 1_000_000, 0) is None  # 환율 없음 → 단가 확인 필요
    monkeypatch.setattr(settings, "USD_KRW_RATE", 1000.0)  # 테스트 값
    assert cost_krw("groq", "openai/gpt-oss-20b", 1_000_000, 1_000_000) == Decimal("375.0000")
    assert cost_krw("huggingface", "meta-llama/Llama-3.1-8B-Instruct", 10, 10) is None  # 단가 null


def test_empty_usd_rate_env_is_none(monkeypatch):
    monkeypatch.setenv("USD_KRW_RATE", "")
    assert Settings().USD_KRW_RATE is None


def test_summary_masks_personal_data():
    s = summarize("제 계좌 110-001-123456, 전화 010-1234-5678, 주민 900101-1234567, a@b.com, Bearer abc.def")
    assert "123456" not in s and "5678" not in s and "1234567" not in s and "a@b.com" not in s and "abc.def" not in s
    assert len(summarize("가" * 500)) == 200
