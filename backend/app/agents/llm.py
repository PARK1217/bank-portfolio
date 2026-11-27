"""공통 LLM 어댑터 — 프로젝트 안의 모든 LLM 호출이 여기를 지난다.

- 제공사 순서: 기존 규칙 그대로 (settings.LLM_PROVIDER 먼저 → groq → mistral → huggingface, 키 있는 것만).
  LLM_PROVIDER_CHAIN 은 만들지 않는다(같은 역할의 기존 변수가 있음).
- 모델: agents.yaml 의 model_level → AGENT_MODEL_{FAST|BALANCED|TOP} ("제공사:모델,…" 또는 이름만). 비면 DEFAULT_MODELS.
- 모델 객체: LangChain 채팅 모델 (ChatGroq / ChatMistralAI / HF 는 OpenAI 호환 라우터라 ChatOpenAI(base_url)).
- 기록: TraceCallbackHandler 가 호출마다 STEP(kind=llm) 을 남기고 usage_metadata 를 그대로 적는다.
  전환 전의 전역 _LAST_USAGE(동시 요청끼리 섞이던 값)는 없앴다 — usage 는 호출 결과로 돌려준다.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import structlog
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage

from ..config import settings
from .config import model_level
from .tracing import TraceCallbackHandler, current_trace

log = structlog.get_logger("agents.llm")

PROVIDERS = ("groq", "mistral", "huggingface")

# 2026-11-27 확인. 전환 전 기본값(groq llama-3.1-8b-instant, mistral open-mistral-7b)은 지원 종료,
# HF 는 모델 이름이 바뀌어(meta-llama/Meta-Llama-3.1-8B-Instruct → meta-llama/Llama-3.1-8B-Instruct) 400 이 났다.
DEFAULT_MODELS = {
    "groq": "openai/gpt-oss-20b",               # Groq 가 llama-3.1-8b-instant 대체로 권장
    "mistral": "ministral-8b-latest",           # Mistral 이 open-mistral-7b 대체로 안내
    "huggingface": "meta-llama/Llama-3.1-8B-Instruct",
}
HF_BASE_URL = "https://router.huggingface.co/v1"
TIMEOUT_SEC = 15.0
TEMPERATURE = 0.3


def has_key(provider: str) -> bool:
    return {
        "groq": bool(settings.GROQ_API_KEY),
        "mistral": bool(settings.MISTRAL_API_KEY),
        "huggingface": bool(settings.HUGGINGFACE_API_KEY),
    }.get(provider, False)


def provider_order() -> list[str]:
    primary = (settings.LLM_PROVIDER or "groq").lower()
    out: list[str] = []
    for c in [primary, *PROVIDERS]:
        if c in PROVIDERS and c not in out and has_key(c):
            out.append(c)
    return out


def is_configured() -> bool:
    return bool(provider_order())


def _level_value(level: str) -> str:
    return {
        "fast": settings.AGENT_MODEL_FAST,
        "balanced": settings.AGENT_MODEL_BALANCED,
        "top": settings.AGENT_MODEL_TOP,
    }.get(level, "") or ""


def models_for(agent_id: str) -> list[tuple[str, str]]:
    """(제공사, 모델) 시도 순서. 키 없는 제공사는 뺀다."""
    order = provider_order()
    raw = [x.strip() for x in _level_value(model_level(agent_id)).split(",") if x.strip()]
    if not raw:
        return [(p, DEFAULT_MODELS[p]) for p in order]
    out: list[tuple[str, str]] = []
    for item in raw:
        if ":" in item and item.split(":", 1)[0] in PROVIDERS:
            p, m = item.split(":", 1)
            if p in order:
                out.append((p, m))
        else:  # 이름만 → 체인의 모든 제공사에 같은 이름
            out.extend((p, item) for p in order)
    seen: set[tuple[str, str]] = set()
    return [x for x in out if not (x in seen or seen.add(x))]


def build_chat_model(provider: str, model: str, *, max_tokens: int = 512, timeout: float | None = None) -> BaseChatModel:
    """제공사별 LangChain 채팅 모델. 테스트·스모크 스크립트는 이 함수 하나만 바꿔 끼운다."""
    common = {"temperature": TEMPERATURE, "max_tokens": max_tokens, "timeout": timeout or TIMEOUT_SEC, "max_retries": 0}
    if provider == "groq":
        from langchain_groq import ChatGroq

        extra = {"reasoning_effort": "low"} if model.startswith("openai/gpt-oss") else {}
        return ChatGroq(model=model, api_key=settings.GROQ_API_KEY, **common, **extra)
    if provider == "mistral":
        from langchain_mistralai import ChatMistralAI

        return ChatMistralAI(model=model, api_key=settings.MISTRAL_API_KEY, **common)
    if provider == "huggingface":
        from langchain_openai import ChatOpenAI

        return ChatOpenAI(model=model, api_key=settings.HUGGINGFACE_API_KEY, base_url=HF_BASE_URL, **common)
    raise ValueError(f"알 수 없는 제공사: {provider}")


@dataclass
class LLMResult:
    text: str
    provider: str
    model: str
    prompt_tokens: int | None
    completion_tokens: int | None
    latency_ms: int
    attempts: list[dict] = field(default_factory=list)
    step_id: object | None = None


def _text_of(msg) -> str:
    t = getattr(msg, "text", None)
    if isinstance(t, str):  # LangChain 1.x: 문자열이면서 호출도 되는 값 → isinstance 먼저
        return t
    c = getattr(msg, "content", "")
    return c if isinstance(c, str) else str(c or "")


async def ainvoke_llm(agent_id: str, system: str, user: str, *, max_tokens: int = 512,
                      timeout: float | None = None) -> LLMResult | None:
    """대체 체인을 앞에서부터 시도해 첫 성공(빈 답 아님)을 돌려준다. 모두 실패하면 None.

    지금 Trace 가 있으면 LLM 1회를 그 에이전트의 단계 1개로 센다(max_steps). 제공사 시도는 STEP(kind=llm) 으로 남는다.
    """
    trace = current_trace()
    parent = trace.current_parent() if trace else None
    if trace is not None:
        trace.count_step(agent_id)
    attempts: list[dict] = []
    for provider, model in models_for(agent_id):
        cb = TraceCallbackHandler(trace, agent_id, parent) if trace is not None else None
        chat = build_chat_model(provider, model, max_tokens=max_tokens, timeout=timeout).with_config(
            metadata={"agent_provider": provider, "agent_model": model, "agent_id": agent_id},
            run_name=f"llm.{provider}",  # 이름에 "agent" 가 있으면 Phoenix 가 LLM 이 아니라 AGENT 로 분류함
        )
        t0 = time.perf_counter()
        try:
            msg = await chat.ainvoke(
                [SystemMessage(content=system), HumanMessage(content=user)],
                config={"callbacks": [cb]} if cb else None,
            )
        except Exception as e:
            ms = int((time.perf_counter() - t0) * 1000)
            attempts.append({"provider": provider, "model": model, "ok": False, "ms": ms,
                             "error": f"{type(e).__name__}: {str(e)[:160]}"})
            log.warning("llm_call_failed", agent_id=agent_id, provider=provider, model=model,
                        error=type(e).__name__)
            continue
        ms = int((time.perf_counter() - t0) * 1000)
        text = _text_of(msg).strip()
        usage = getattr(msg, "usage_metadata", None) or {}
        attempts.append({"provider": provider, "model": model, "ok": bool(text), "ms": ms})
        if not text:
            if cb and cb.last_step is not None:
                cb.last_step.error = "빈 답"
            continue
        log.info("llm_call", agent_id=agent_id, provider=provider, model=model,
                 prompt_tokens=usage.get("input_tokens"), completion_tokens=usage.get("output_tokens"))
        return LLMResult(
            text=text, provider=provider, model=model,
            prompt_tokens=usage.get("input_tokens"), completion_tokens=usage.get("output_tokens"),
            latency_ms=ms, attempts=attempts,
            step_id=cb.last_step.step_id if cb and cb.last_step else None,
        )
    return None
