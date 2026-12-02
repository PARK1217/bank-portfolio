"""공통 LLM 어댑터 — 프로젝트 안의 모든 LLM 호출이 여기를 지난다.

- 제공사: OpenAI · Anthropic 두 개만 (2026-12-02 결정, Groq·Mistral·HF 호출·대체 경로는 지움).
- 순서(작업 종류별): 관리자 화면에서 고른 1·2순위(AI_APP_SETTING) → 키가 있는 나머지 기본 모델(Anthropic → OpenAI).
  사용자가 챗봇에서 모델을 고르면 그 모델 하나만 시도한다(실패하면 안내 + 다른 모델로 다시 묻기).
- 작업 종류: agents.yaml 의 model_level — fast(빠른 응답) / 나머지는 balanced(일반 답변).
- 모델 객체: LangChain ChatOpenAI / ChatAnthropic. 새 모델은 생각(reasoning) 토큰도 max_tokens 에 들어가므로
  최소 여유를 주고, temperature 는 보내지 않는다(기본값이 아니면 거부하는 모델이 있음).
- 기록: TraceCallbackHandler 가 호출마다 STEP(kind=llm) 을 남기고 usage_metadata 를 그대로, 비용은 달러로 적는다.
- 하루 비용 상한(AI_DAILY_BUDGET_USD)에 닿으면 부르지 않고 BudgetReached.
- 시험 호출(check_model): 가장 짧은 출력으로 키·크레딧·모델 이름을 확인, 결과는 10분 기억(화면을 열 때마다 돈이 나가지 않게).
- AI 호출 기록: 시도마다 CallRecord 1건(실패·빈 답·2순위 대체 포함) → agents/calllog.py (원문은 주인 정책대로).
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from datetime import datetime

import structlog
# 제공사 패키지는 모듈을 불러올 때(서버 시작 때) 같이 불러온다. 요청 안에서 처음 import 하면
# 수 초~수십 초 동안 이벤트 루프가 멈춰 다른 요청까지 기다린다(로컬 확인 때 첫 요청 44초).
from langchain_anthropic import ChatAnthropic
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

from ..config import settings
from . import budget, calllog
from .config import model_level
from .model_settings import CHAIN_LEVELS, PROVIDERS, model_chains
from .tracing import TraceCallbackHandler, cost_usd, current_trace

log = structlog.get_logger("agents.llm")

# 기본 모델(관리자 설정이 없을 때). 둘 다 공개 데모 기준(입력 $0.5/100만 이하) 안의 싼 모델.
DEFAULT_MODELS = {"openai": "gpt-6-luna", "anthropic": "claude-haiku-5-5"}
# 저장한 설정이 없을 때의 순서 — 1순위 claude-haiku-5-5, 2순위 gpt-6-luna (2026-12-02 결정: OpenAI 무료 등급은
# 하루 토큰 한도를 여러 프로젝트가 같이 써서 몇 시간씩 막힘. 크레딧이 있는 Anthropic 을 앞에)
DEFAULT_ORDER = ("anthropic", "openai")
PROVIDER_LABEL = {"openai": "OpenAI", "anthropic": "Anthropic"}
TIMEOUT_SEC = 30.0
REASONING_MIN_MAX_TOKENS = 4000   # 생각 토큰 포함 — kitten 과 같은 값
CHECK_TIMEOUT_SEC = 30.0
CHECK_CACHE_SEC = 600


class ModelFailed(RuntimeError):
    """사용자가 고른 모델(또는 체인 전부)이 답하지 못함."""

    def __init__(self, attempts: list[dict]):
        super().__init__("모든 모델 실패")
        self.attempts = attempts


def has_key(provider: str) -> bool:
    return {"openai": bool(settings.OPENAI_API_KEY), "anthropic": bool(settings.ANTHROPIC_API_KEY)}.get(provider, False)


def provider_order() -> list[str]:
    return [p for p in PROVIDERS if has_key(p)]


def is_configured() -> bool:
    return bool(provider_order())


def level_of(agent_id: str) -> str:
    lv = model_level(agent_id)
    return lv if lv in CHAIN_LEVELS else "balanced"


def models_for(agent_id: str, requested: tuple[str, str] | None = None) -> list[tuple[str, str]]:
    """(제공사, 모델) 시도 순서. 키 없는 제공사는 뺀다. requested 가 있으면 그 모델 하나만."""
    if requested is not None:
        return [requested] if has_key(requested[0]) else []
    out: list[tuple[str, str]] = []
    for ref in model_chains().get(level_of(agent_id)) or []:
        pair = (ref["provider"], ref["model"])
        if has_key(pair[0]) and pair not in out:
            out.append(pair)
    for p in DEFAULT_ORDER:  # 관리자 1·2순위가 모두 실패하면 키가 있는 나머지 기본 모델이 대체
        pair = (p, DEFAULT_MODELS[p])
        if has_key(p) and pair not in out:
            out.append(pair)
    return out


def build_chat_model(provider: str, model: str, *, max_tokens: int = 512, timeout: float | None = None) -> BaseChatModel:
    """제공사별 LangChain 채팅 모델. 테스트·스모크 스크립트는 이 함수 하나만 바꿔 끼운다."""
    mt = max(max_tokens, REASONING_MIN_MAX_TOKENS)
    if provider == "openai":
        chat = ChatOpenAI(model=model, api_key=settings.OPENAI_API_KEY, max_tokens=mt,
                          timeout=timeout or TIMEOUT_SEC, max_retries=0)
    elif provider == "anthropic":
        chat = ChatAnthropic(model=model, api_key=settings.ANTHROPIC_API_KEY, max_tokens=mt,
                             default_request_timeout=timeout or TIMEOUT_SEC, max_retries=0)
    else:
        raise ValueError(f"알 수 없는 제공사: {provider}")
    # 생각 수준(effort)은 모델 정보(profile)에 그 값이 있을 때만 보낸다 — 지원하지 않는 모델(예: claude-haiku-5-5)에
    # 보내면 400 으로 거절된다. 패키지가 모르는 새 모델 이름은 profile 이 비어 보내지 않는다.
    effort = settings.LLM_REASONING_EFFORT
    levels = (getattr(chat, "profile", None) or {}).get("reasoning_effort_levels") or []
    if effort and effort in levels:
        chat = chat.model_copy(update={"reasoning_effort": effort})
    return chat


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
    record: object | None = None   # calllog.CallRecord — 챗봇이 질문·근거 칸을 더 채운다


def _text_of(msg) -> str:
    t = getattr(msg, "text", None)
    if isinstance(t, str):  # LangChain 1.x: 문자열이면서 호출도 되는 값 → isinstance 먼저
        return t
    c = getattr(msg, "content", "")
    if isinstance(c, list):  # Anthropic: [{"type": "thinking"...}, {"type": "text", "text": ...}]
        return "".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
    return c if isinstance(c, str) else str(c or "")


async def ainvoke_llm(agent_id: str, system: str, user: str, *, max_tokens: int = 512,
                      timeout: float | None = None, requested: tuple[str, str] | None = None,
                      raise_on_fail: bool = False) -> LLMResult | None:
    """대체 체인을 앞에서부터 시도해 첫 성공(빈 답 아님)을 돌려준다. 모두 실패하면 None(raise_on_fail 이면 ModelFailed).

    - 하루 비용 상한에 닿았으면 부르지 않고 BudgetReached.
    - 지금 Trace 가 있으면 LLM 1회를 그 에이전트의 단계 1개로 센다(max_steps). 제공사 시도는 STEP(kind=llm) 으로 남는다.
    """
    from ..db import get_pool

    try:
        pool = get_pool()
    except RuntimeError:
        pool = None
    await budget.check(pool)
    trace = current_trace()
    parent = trace.current_parent() if trace else None
    if trace is not None:
        trace.count_step(agent_id)
    attempts: list[dict] = []
    for rank, (provider, model) in enumerate(models_for(agent_id, requested), start=1):
        cb = TraceCallbackHandler(trace, agent_id, parent) if trace is not None else None
        base = build_chat_model(provider, model, max_tokens=max_tokens, timeout=timeout)
        chat = base.with_config(
            metadata={"agent_provider": provider, "agent_model": model, "agent_id": agent_id},
            run_name=f"llm.{provider}",  # 이름에 "agent" 가 있으면 Phoenix 가 LLM 이 아니라 AGENT 로 분류함
        )
        rec = calllog.CallRecord(
            agent_id=agent_id, provider=provider, model=model, rank=rank, system=system, user=user,
            settings=_settings_of(base, max_tokens, timeout, requested is not None))
        t0 = time.perf_counter()
        try:
            msg = await chat.ainvoke(
                [SystemMessage(content=system), HumanMessage(content=user)],
                config={"callbacks": [cb]} if cb else None,
            )
        except Exception as e:
            ms = int((time.perf_counter() - t0) * 1000)
            kind = classify_error(e)
            attempts.append({"provider": provider, "model": model, "ok": False, "ms": ms,
                             "kind": kind, "error": _clean(f"{type(e).__name__}: {e}")[:160]})
            log.warning("llm_call_failed", agent_id=agent_id, provider=provider, model=model,
                        error=type(e).__name__, kind=kind)
            rec.status, rec.error_kind, rec.latency_ms = "ERROR", calllog.ERROR_CODE.get(kind, "error"), ms
            rec.error_message = f"{type(e).__name__}: {e}"
            rec.step_id = cb.last_step.step_id if cb and cb.last_step else None
            await calllog.record(rec)
            continue
        ms = int((time.perf_counter() - t0) * 1000)
        text = _text_of(msg).strip()
        usage = getattr(msg, "usage_metadata", None) or {}
        details = usage.get("input_token_details") or {}
        attempts.append({"provider": provider, "model": model, "ok": bool(text), "ms": ms})
        rec.latency_ms, rec.output = ms, text
        rec.input_tokens, rec.output_tokens = usage.get("input_tokens"), usage.get("output_tokens")
        rec.cache_read_tokens, rec.cache_write_tokens = details.get("cache_read"), details.get("cache_creation")
        rec.cost_usd = cost_usd(provider, model, rec.input_tokens, rec.output_tokens)
        rec.step_id = cb.last_step.step_id if cb and cb.last_step else None
        if not text:
            if cb and cb.last_step is not None:
                cb.last_step.error = "빈 답"
            rec.status, rec.error_kind = "EMPTY", "empty"
            await calllog.record(rec)
            continue
        await calllog.record(rec)
        log.info("llm_call", agent_id=agent_id, provider=provider, model=model,
                 prompt_tokens=usage.get("input_tokens"), completion_tokens=usage.get("output_tokens"))
        return LLMResult(
            text=text, provider=provider, model=model,
            prompt_tokens=usage.get("input_tokens"), completion_tokens=usage.get("output_tokens"),
            latency_ms=ms, attempts=attempts,
            step_id=cb.last_step.step_id if cb and cb.last_step else None, record=rec,
        )
    if raise_on_fail:
        raise ModelFailed(attempts)
    return None


def _settings_of(chat, requested_max_tokens: int, timeout: float | None, user_choice: bool) -> dict:
    """실제로 보낸 설정. temperature 는 보내지 않는다(None = 미전송)."""
    return {
        "max_tokens": getattr(chat, "max_tokens", None),
        "requested_max_tokens": requested_max_tokens,
        "reasoning_effort": getattr(chat, "reasoning_effort", None),
        "temperature": None,
        "timeout_s": timeout or TIMEOUT_SEC,
        "user_choice": user_choice,
    }


# ---------------------------------------------------------------------------
# 시험 호출 — 키·크레딧·모델 이름 확인 (kitten checkModel 과 같은 상태 종류)
# ---------------------------------------------------------------------------

CHECK_REASON = {
    "ok": "사용 가능",
    "no_key": "서버에 이 회사 키가 없음",
    "auth": "키가 잘못됐거나 권한 없음",
    "credit": "크레딧(잔액) 부족",
    "not_found": "없는 모델 이름이거나 이 키로 쓸 수 없는 모델",
    "rate_limit": "요청이 몰려 잠시 막힘 — 잠시 뒤 다시 확인",
    "quota": "사용 한도를 다 씀(몇 시간 뒤 풀림)",
    "timeout": "응답 없음(30초)",
    "empty": "빈 응답",
    "error": "호출 실패",
}

_check_cache: dict[tuple[str, str], dict] = {}
_CHECK_PROMPT = "ok 라고만 답해."
_KEY_PAT = re.compile(r"(sk-[A-Za-z0-9_\-]{6,}|sk-ant-[A-Za-z0-9_\-]{6,}|Bearer\s+\S+)")


def _clean(text: str) -> str:
    """오류 원문에서 키 모양을 지운다(키 값은 화면·로그·응답 어디에도 남기지 않음)."""
    return _KEY_PAT.sub("***", text)


def classify_error(err: BaseException) -> str:
    status = getattr(err, "status_code", None) or getattr(getattr(err, "response", None), "status_code", None)
    body = getattr(err, "body", None)
    text = f"{type(err).__name__} {getattr(err, 'code', '')} {body or ''} {err}".lower()
    if isinstance(err, (asyncio.TimeoutError, TimeoutError)) or re.search(r"timed? ?out|timeout", text):
        return "timeout"
    # 크레딧 없음: OpenAI insufficient_quota·"no credits remaining" / Anthropic "credit balance is too low".
    # 몰림 제한 안내문에도 결제 페이지 주소(/account/billing)·"add a payment method" 가 붙어 오므로 billing 단어로는 판단하지 않는다.
    if re.search(r"insufficient_quota|credit balance|exceeded your current quota|no credits|credits? remaining|"
                 r"out of credits|balance is too low", text):
        return "credit"
    if status in (401, 403) or re.search(r"authentication|invalid.{0,20}(api.?)?key|permission", text):
        return "auth"
    if status == 404 or re.search(r"model_not_found|not[_ ]found|does not exist|unknown model|invalid model", text):
        return "not_found"
    if status == 429 or re.search(r"rate.?limit|too many requests", text):
        # "try again in 21h59m" 처럼 오래 기다려야 하면 한도 소진(무결제 등급 하루 토큰 한도 등) — 기다리지 않고 다음 모델로
        m = re.search(r"try again in (?:(\d+)h)?(?:(\d+)m(?!s))?(?:([\d.]+)s)?", text)
        if m and any(m.groups()):
            wait = int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + float(m.group(3) or 0)
            if wait > 120:
                return "quota"
        return "rate_limit"
    return "error"


def cached_check(provider: str, model: str) -> dict | None:
    hit = _check_cache.get((provider, model))
    if hit and time.time() - hit["_ts"] < CHECK_CACHE_SEC:
        return {k: v for k, v in hit.items() if not k.startswith("_")}
    return None


async def check_model(provider: str, model: str, *, force: bool = False) -> dict:
    """짧은 시험 호출. 실행 기록·비용 상한에는 넣지 않는다(관리자 확인용, 토큰 몇 개)."""
    if not force and (hit := cached_check(provider, model)):
        return hit

    async def done(kind: str, output: str | None = None, usage: dict | None = None, **extra) -> dict:
        r = {"provider": provider, "model": model, "ok": kind == "ok", "kind": kind,
             "reason": CHECK_REASON[kind], "checked_at": datetime.now().isoformat(timespec="seconds"), **extra}
        if kind != "no_key":  # 키 문제는 서버 설정이라 기억하지 않음(넣고 바로 다시 확인할 수 있게)
            _check_cache[(provider, model)] = {**r, "_ts": time.time()}
            # AI 호출 기록 — 시험 호출도 한 줄(정해진 문구라 원문 저장, 실행 기록·비용 상한과는 별개)
            await calllog.write_alone(calllog.CallRecord(
                agent_id="model_check", provider=provider, model=model, rank=None, system=None,
                user=_CHECK_PROMPT, output=output, latency_ms=extra.get("latency_ms"),
                input_tokens=(usage or {}).get("input_tokens"), output_tokens=(usage or {}).get("output_tokens"),
                cost_usd=cost_usd(provider, model, (usage or {}).get("input_tokens"), (usage or {}).get("output_tokens")),
                status="OK" if kind == "ok" else ("EMPTY" if kind == "empty" else "ERROR"),
                error_kind=None if kind == "ok" else calllog.ERROR_CODE.get(kind, "error"),
                error_message=extra.get("detail"), settings={"max_tokens": 16, "timeout_s": CHECK_TIMEOUT_SEC}))
        return r

    if provider not in PROVIDERS:
        raise ValueError(f"모르는 제공사: {provider}")
    if not has_key(provider):
        return await done("no_key")
    t0 = time.perf_counter()
    try:
        msg = await asyncio.wait_for(
            build_chat_model(provider, model, max_tokens=16, timeout=CHECK_TIMEOUT_SEC).ainvoke(
                [HumanMessage(content=_CHECK_PROMPT)]),
            timeout=CHECK_TIMEOUT_SEC + 5)
    except Exception as e:
        return await done(classify_error(e), detail=_clean(str(e))[:200],
                          latency_ms=int((time.perf_counter() - t0) * 1000))
    ms = int((time.perf_counter() - t0) * 1000)
    text = _text_of(msg).strip()
    return await done("ok" if text else "empty", output=text, usage=getattr(msg, "usage_metadata", None), latency_ms=ms)


def clear_check_cache() -> None:
    _check_cache.clear()
