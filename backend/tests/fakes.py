"""가짜 LangChain 채팅 모델 — 키 없이 어댑터·콜백·비용·실행 기록 경로를 실제로 돌린다.

usage_metadata · response_metadata 를 넣은 AIMessage 를 돌려주므로 TraceCallbackHandler 가
실제 제공사 응답과 같은 경로로 토큰을 적는다.
"""

from __future__ import annotations

from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult


class FakeChatModel(BaseChatModel):
    owner: Any = None          # tests.conftest.FakeLLM
    provider: str = "openai"
    model_name: str = "fake-model"

    @property
    def _llm_type(self) -> str:
        return "fake-chat"

    def _reply(self, messages: list[BaseMessage]) -> ChatResult:
        fl = self.owner
        system = messages[0].content if messages else ""
        user = messages[-1].content if messages else ""
        fl.calls.append((system, user))
        ans = fl.answer
        if callable(ans) and not isinstance(ans, Exception):
            ans = ans(system, user, self.provider, self.model_name)
        if isinstance(ans, Exception):
            raise ans
        text = ans or ""
        usage = {"input_tokens": fl.prompt_tokens, "output_tokens": fl.completion_tokens,
                 "total_tokens": fl.prompt_tokens + fl.completion_tokens}
        msg = AIMessage(content=text, usage_metadata=usage,
                        response_metadata={"model_name": self.model_name, "finish_reason": "stop"})
        return ChatResult(generations=[ChatGeneration(message=msg)], llm_output={"model_name": self.model_name})

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return self._reply(messages)

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return self._reply(messages)


def make_fake_chat_model(owner, provider: str, model: str) -> FakeChatModel:
    return FakeChatModel(owner=owner, provider=provider, model_name=model)
