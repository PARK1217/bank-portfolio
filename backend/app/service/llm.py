"""LLM 호출 겉모습 — 실제 호출은 공통 어댑터(app/agents/llm.py)가 한다.

전환 전에는 이 모듈이 제공사별 httpx 호출과 토큰 기록(전역 _LAST_USAGE)을 직접 했다.
지금은 기존 호출 지점(답변 평가·이상거래 설명·FAQ 초안·질문 다시 쓰기)이 import 를 바꾸지 않도록
`chat_completion(system, user, max_tokens=...)` 형태만 남기고, 어느 에이전트의 호출인지를 agent_id 로 받는다.

가이드 §3.7 환각 방지: 호출 측에서 근거 점수가 임계값 미만이면 부르지 않는다 (이 모듈은 단순 전달).
실패하면 None — 호출 측은 대체 응답을 쓴다.
"""

from __future__ import annotations

from ..agents.llm import ainvoke_llm, is_configured, provider_order

__all__ = ["chat_completion", "is_configured", "provider_order"]


async def chat_completion(
    system_prompt: str, user_prompt: str, *, max_tokens: int = 512, agent_id: str = "faq_agent"
) -> str | None:
    """대체 체인 중 첫 성공 답을 돌려준다. 모두 실패하면 None."""
    res = await ainvoke_llm(agent_id, system_prompt, user_prompt, max_tokens=max_tokens)
    return res.text if res else None
