"""에이전트 도구 — 기존 함수를 감싸기만 한다(로직은 옮기지 않음). 모두 읽기 전용.

- `@tool(response_format="content_and_artifact")`: LLM 용 짧은 글(content)과 코드용 값(artifact)을 함께 돌려준다.
- DB 는 `readonly_conn()` 으로만 닿는다. 이 파일에는 쓰기 함수·쓰기 SQL 을 두지 않는다
  (tests/test_agent_tools_guard.py 가 소스를 검사한다).
- 호출은 `call_tool()` 로 한다 — 실행 기록 단계(kind=tool)와 max_steps 계산이 여기서 된다.
"""

from __future__ import annotations

import uuid
from typing import Any

from langchain_core.tools import BaseTool, tool

from ..service.chatbot_actions import actions_for
from ..service.chatbot_fraud_guard import _ACTIONS as _SAFETY_ACTIONS
from ..service.chatbot_fraud_guard import _ANSWER as _SAFETY_ANSWER
from ..service.chatbot_product_recommender import fetch_products
from ..service.chatbot_query_rewrite import normalize_query
from ..service.chatbot_suggestions import follow_up_questions
from ..service.fds_rules import RULES_META
from .readonly import readonly_conn
from .retriever import PgVectorFaqRetriever
from .tracing import current_trace, summarize


@tool(response_format="content_and_artifact")
def rewrite_query(message: str) -> tuple[str, str]:
    """질문을 검색하기 좋게 규칙으로 정리한다(음차→약어, 구어·이모지 제거). LLM 을 쓰지 않는다."""
    out = normalize_query(message)
    return out, out


@tool(response_format="content_and_artifact")
async def search_knowledge(query: str, audience: str = "USER") -> tuple[str, list[dict]]:
    """약관·FAQ·직원 SOP 를 pgvector 로 찾는다(top-5, 코사인 거리). audience 에 따라 볼 수 있는 문서가 다르다."""
    docs = await PgVectorFaqRetriever(audience=audience, k=5).ainvoke(query)
    rows = [d.metadata for d in docs]
    brief = "; ".join(f'#{r["FAQ_ID"]} {r.get("CATEGORY")} {float(r["distance"]):.3f}' for r in rows)
    return brief or "결과 없음", rows


@tool(response_format="content_and_artifact")
async def get_follow_ups(user_question: str, matched_category: str | None = None,
                         matched_faq_id: int | None = None, audience: str = "USER") -> tuple[str, list[str]]:
    """같은 카테고리의 다른 FAQ 질문(없으면 질문과 단어가 겹치는 질문) 3개를 찾는다."""
    async with readonly_conn() as conn:
        qs = await follow_up_questions(user_question=user_question, matched_category=matched_category,
                                       matched_faq_id=matched_faq_id, k=3, audience=audience, conn=conn)
    return " / ".join(qs) or "없음", qs


@tool(response_format="content_and_artifact")
def suggest_actions(category: str | None, question: str | None, answer: str | None,
                    audience: str = "USER") -> tuple[str, list[dict]]:
    """FAQ 카테고리·키워드로 답변 아래 이동 버튼(최대 4개)을 정한다. ADMIN 은 빈 목록."""
    acts = actions_for(category=category, question=question, answer=answer, audience=audience)
    return ", ".join(a["href"] for a in acts) or "없음", acts


@tool(response_format="content_and_artifact")
async def list_products(product_type: str) -> tuple[str, list[dict]]:
    """판매 중인 상품을 종류(DEPOSIT/INSTALL/LOAN/FOREIGN/SAVING)별로 최대 10개 조회한다. 가입은 하지 않는다."""
    async with readonly_conn() as conn:
        products = await fetch_products(product_type, conn=conn)
    return ", ".join(p["product_name"] for p in products) or "없음", products


@tool(response_format="content_and_artifact")
def get_safety_script() -> tuple[str, dict]:
    """부정거래·사고 신고 때 보여 줄 정해진 긴급 연락처 안내와 신고 이동 버튼."""
    return _SAFETY_ANSWER, {"answer": _SAFETY_ANSWER, "actions": [dict(a) for a in _SAFETY_ACTIONS]}


@tool(response_format="content_and_artifact")
def get_rule_descriptions(fired_rules: list[str]) -> tuple[str, list[str]]:
    """FDS 규칙 코드를 사람이 읽는 설명으로 바꾼다(코드는 LLM 에 넘기지 않기 위해)."""
    descs = [RULES_META.get(r, ("?", 0))[0] for r in fired_rules]
    return "\n".join(f"- {d}" for d in descs) or "- (없음)", descs


TOOLS: dict[str, BaseTool] = {
    t.name: t for t in (
        rewrite_query, search_knowledge, get_follow_ups, suggest_actions,
        list_products, get_safety_script, get_rule_descriptions,
    )
}


def tools_for(agent_id: str) -> list[BaseTool]:
    from .config import agent_config

    return [TOOLS[n] for n in (agent_config(agent_id).get("tools") or [])]


async def call_tool(agent_id: str, name: str, args: dict[str, Any]) -> Any:
    """도구를 부르고 artifact(코드용 값)를 돌려준다. 에이전트의 도구 목록(agents.yaml)에 없는 도구는 거절."""
    allowed = {t.name for t in tools_for(agent_id)}
    if name not in allowed:
        raise PermissionError(f"{agent_id} 는 도구 {name} 를 쓸 수 없습니다")
    trace = current_trace()
    step = None
    if trace is not None:
        trace.count_step(agent_id)
        step = trace.add("tool", name, agent_id=agent_id, input=args)
    try:
        msg = await TOOLS[name].ainvoke({"type": "tool_call", "id": uuid.uuid4().hex, "name": name, "args": args})
    except Exception as e:
        if step is not None:
            step.done(error=f"{type(e).__name__}: {e}")
        raise
    if step is not None:
        step.done(summarize(msg.content))
    return msg.artifact
