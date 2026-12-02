"""에이전트 연결 (LangGraph) 과 실행 함수 — 그래프 정의는 이 파일 한 곳.

채팅 (POST /chatbot/messages · /admin/chatbot/messages)

  START → pre_guard ─┬→ finalize                       (욕설·인사·단답 / 권한 / 범위 밖)
                     └→ router ─┬→ clarify ──────────→ finalize   (다중 주제 · 이체 갈래 되묻기)
                                ├→ product_agent ────→ finalize
                                ├→ incident_agent ───→ finalize
                                └→ faq_agent ─┬──────→ finalize
                                              └→ router_llm ─┬→ product_agent → finalize
                                                             ├→ incident_agent → finalize
                                                             └→ finalize       (원래 답)
  finalize → END · 되돌아가는 연결 없음 (recursion_limit = AGENT_RECURSION_LIMIT)

노드 1개짜리 그래프: fds_explain_agent(entry=fds) · faq_draft_agent(entry=admin) · answer_eval_agent(entry=eval)
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from langgraph.graph import END, START, StateGraph

from ..config import settings
from . import nodes
from .state import ChatState, SingleState
from .tracing import Trace, current_trace, use_trace

AGENT_NODES = ("product_agent", "incident_agent", "faq_agent")

_chat_graph = None
_single_graphs: dict[str, Any] = {}


def build_chat_graph():
    g = StateGraph(ChatState)
    g.add_node("pre_guard", nodes.pre_guard)
    g.add_node("router", nodes.router_node)
    g.add_node("clarify", nodes.clarify)
    g.add_node("product_agent", nodes.product_agent)
    g.add_node("incident_agent", nodes.incident_agent)
    g.add_node("faq_agent", nodes.faq_agent)
    g.add_node("router_llm", nodes.router_llm)
    g.add_node("finalize", nodes.finalize)

    g.add_edge(START, "pre_guard")
    g.add_conditional_edges("pre_guard", nodes.after_pre_guard, {"router": "router", "finalize": "finalize"})
    g.add_conditional_edges("router", nodes.after_router, {
        "clarify": "clarify", "product_agent": "product_agent",
        "incident_agent": "incident_agent", "faq_agent": "faq_agent"})
    g.add_conditional_edges("faq_agent", nodes.after_faq, {"router_llm": "router_llm", "finalize": "finalize"})
    g.add_conditional_edges("router_llm", nodes.after_router_llm, {
        "product_agent": "product_agent", "incident_agent": "incident_agent", "finalize": "finalize"})
    for n in ("clarify", "product_agent", "incident_agent"):
        g.add_edge(n, "finalize")
    g.add_edge("finalize", END)
    return g.compile()


def chat_graph():
    global _chat_graph
    if _chat_graph is None:
        _chat_graph = build_chat_graph()
    return _chat_graph


def mermaid() -> str:
    """README·백오피스용 구성도."""
    return chat_graph().get_graph().draw_mermaid()


def user_ref(customer_no: int, audience: str) -> str:
    who = "ADMIN" if (audience or "").upper() == "ADMIN" else "CUSTOMER"
    return f"{who}:****{str(customer_no)[-2:]}"


async def run_chat(*, customer_no: int, message: str, audience: str, session_id: int, tokens,
                   requested: tuple[str, str] | None = None, user_type: str = "member") -> dict:
    trace = Trace(entry="chat", request=message, user_ref=user_ref(customer_no, audience),
                  audience=audience, session_id=session_id, user_type=user_type,
                  requested_model=f"{requested[0]}:{requested[1]}" if requested else None)
    with use_trace(trace):
        out = await chat_graph().ainvoke(
            {"customer_no": customer_no, "message": message, "audience": audience,
             "session_id": session_id, "tokens": tokens, "requested": requested, "user_type": user_type},
            config={"recursion_limit": settings.AGENT_RECURSION_LIMIT, "run_name": "chatbot",
                    "metadata": {"session.id": session_id, "rbac.audience": audience}},
        )
    return out["assistant_message"]


# ---------------------------------------------------------------------------
# 노드 1개짜리 그래프 — 채팅 밖에서 LLM 을 쓰는 기능 에이전트
# ---------------------------------------------------------------------------

def _single_graph(agent_id: str, fn: Callable[[dict], Awaitable[Any]]):
    if agent_id not in _single_graphs:
        async def node(state: SingleState) -> dict:
            t = current_trace()
            if t is None:
                return {"result": await fn(state["inputs"])}
            with t.span("agent", agent_id, agent_id=agent_id, input=state["inputs"].get("summary")) as st:
                result = await fn(state["inputs"])
                st.done(result)
            return {"result": result}

        g = StateGraph(SingleState)
        g.add_node(agent_id, node)
        g.add_edge(START, agent_id)
        g.add_edge(agent_id, END)
        _single_graphs[agent_id] = g.compile()
    return _single_graphs[agent_id]


async def run_single(*, entry: str, agent_id: str, fn: Callable[[dict], Awaitable[Any]], inputs: dict,
                     outcome_of: Callable[[Any], tuple[str, str]], parent_run_id=None, user_ref: str | None = None,
                     audience: str | None = None, user_type: str = "system",
                     content_owner: str | None = None) -> Any:
    """기능 에이전트 1개를 그래프로 실행하고 실행 기록을 따로 저장한다(실패해도 결과에는 영향 없음)."""
    from ..db import get_pool

    trace = Trace(entry=entry, request=inputs.get("summary"), parent_run_id=parent_run_id,
                  user_ref=user_ref, audience=audience, user_type=user_type, content_owner=content_owner)
    with use_trace(trace):
        try:
            out = await _single_graph(agent_id, fn).ainvoke(
                {"inputs": inputs}, config={"recursion_limit": settings.AGENT_RECURSION_LIMIT, "run_name": agent_id})
        except Exception as e:
            trace.close(status="error", outcome="exception", route=agent_id, error=f"{type(e).__name__}: {e}")
            await trace.persist_alone(get_pool())
            raise
    result = out["result"]
    status, outcome = outcome_of(result)
    trace.close(status=status, outcome=outcome, route=agent_id)
    await trace.persist_alone(get_pool())
    return result
