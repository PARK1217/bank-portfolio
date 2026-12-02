"""챗봇 그래프 노드 — 전환 전 chat_send 의 분기를 같은 순서·같은 문구로 나눠 옮김.

노드는 응답 조각(reply)과 저장할 값(store)만 만들고, DB 쓰기(메시지·LLM 로그·실행 기록)는 finalize 한 곳에서 한다.
reply 의 키 구성은 경로마다 전환 전과 같다(예: 가드 응답에는 actions 키가 없음).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import nullcontext

import structlog

from ..db import get_pool
from ..service import chatbot as cb
from ..service.chatbot_authz_guard import detect_authz_violation
from ..service.chatbot_cache import get_cached, put_cached
from ..service.chatbot_multi_topic import build_multi_topic_reply
from ..service.chatbot_offscope_guard import detect_offscope
from ..service.chatbot_product_recommender import build_recommendation
from ..service.chatbot_prompts import build_system_prompt
from ..service.token import ResourceType
from . import calllog
from . import router as rt
from . import user_models as um
from .budget import BudgetReached
from .llm import ModelFailed, ainvoke_llm
from .state import ChatState
from .tools import call_tool
from .tracing import current_trace, trace_enabled

log = structlog.get_logger("agents.nodes")

# 결과 코드 → 실행 상태 (AI_AGENT_RUN.STATUS)
STATUS_OF = {
    "early_greeting": "ok",
    "early_empty": "refused", "early_tiny": "refused", "early_profanity": "refused",
    "authz_refusal": "refused", "offscope_refusal": "refused",
    "multi_topic": "handoff", "menu_disambiguate": "handoff", "safety": "handoff",
    "recommend": "ok", "recommend_empty": "handoff",
    "faq_keyword": "ok", "faq_faq": "ok", "vector_llm": "ok", "vector_cache_hit": "ok",
    "vector_llm_failed": "error", "model_failed": "error",
    "budget_reached": "refused",
    "no_match": "handoff", "not_found": "handoff",
}


def run_status(outcome: str | None) -> str:
    base = (outcome or "").removeprefix("rerouted_")
    return STATUS_OF.get(base, "ok")


def _span(kind: str, name: str, agent_id: str | None = None, input=None):
    t = current_trace()
    return t.span(kind, name, agent_id=agent_id, input=input) if t is not None else nullcontext()


def _guard_reply(content: str, intent: str | None = None) -> dict:
    r = {"content": content, "rag_tier_cd": None, "sources": [], "confidence": "HIGH", "follow_up_questions": []}
    if intent:
        r["intent"] = intent
    return r


# ---------------------------------------------------------------------------
# 앞단 가드 (정해진 코드) — _early_reply → 권한 → 범위 밖
# ---------------------------------------------------------------------------

def _early_kind(message: str) -> str:
    txt = (message or "").strip()
    if not txt:
        return "early_empty"
    if cb._PROFANITY.search(txt):
        return "early_profanity"
    if cb._TINY.match(txt):
        return "early_tiny"
    return "early_greeting"


async def pre_guard(state: ChatState) -> dict:
    msg, aud = state["message"], state["audience"]
    with _span("guard", "pre_guard", input=msg) as st:
        short = cb._early_reply(msg, aud)
        if short is not None:
            out = {"outcome": _early_kind(msg), "route": "pre_guard", "reply": _guard_reply(short)}
        elif (refusal := detect_authz_violation(msg, aud)) is not None:
            log.info("chatbot_authz_guard", session_id=state["session_id"], audience=aud)
            out = {"outcome": "authz_refusal", "route": "pre_guard", "reply": _guard_reply(refusal, "REFUSAL")}
        elif (refusal := detect_offscope(msg, aud)) is not None:
            log.info("chatbot_offscope_guard", session_id=state["session_id"], audience=aud)
            out = {"outcome": "offscope_refusal", "route": "pre_guard", "reply": _guard_reply(refusal, "REFUSAL")}
        else:
            out = {}
        if st is not None:
            st.done(out.get("outcome") or "통과")
    return out


def after_pre_guard(state: ChatState) -> str:
    return "finalize" if state.get("reply") else "router"


# ---------------------------------------------------------------------------
# 안내 에이전트 (라우터)
# ---------------------------------------------------------------------------

async def router_node(state: ChatState) -> dict:
    with _span("router", "router", agent_id="router", input=state["message"]) as st:
        r = rt.rule_route(state["message"], state["audience"])
        if st is not None:
            st.done(f'{r["route"]} (규칙)')
    out = {"rule_route": r["route"], "route": r["route"]}
    for k in ("clarify_kind", "multi_topics", "menu", "product_type", "partial"):
        if k in r:
            out[k] = r[k]
    return out


def after_router(state: ChatState) -> str:
    return state["rule_route"]


async def router_llm(state: ChatState) -> dict:
    """애매할 때만 — faq_agent 가 근거 부족으로 끝났고 부분 신호가 있을 때 LLM 분류 1회."""
    with _span("router", "router_llm", agent_id="router", input=state["message"]) as st:
        choice = await rt.llm_route(state["message"])
        p = state.get("partial") or {}
        if choice == "product" and not p.get("product"):
            choice = None  # 상품 종류를 모르면 목록을 만들 수 없음 → 원래 답
        if st is not None:
            st.done(f"{choice or '실패/없음'} → {'원래 답' if choice in (None, 'faq') else choice + '_agent'}")
    out: dict = {"llm_route": choice}
    if choice == "product":
        out.update(route="product_agent", product_type=p["product"])
    elif choice == "incident":
        out.update(route="incident_agent")
    return out


def after_router_llm(state: ChatState) -> str:
    return {"product": "product_agent", "incident": "incident_agent"}.get(state.get("llm_route") or "", "finalize")


def _rerouted(state: ChatState, outcome: str) -> str:
    return f"rerouted_{outcome}" if state.get("llm_route") else outcome


# ---------------------------------------------------------------------------
# 되묻기 (정해진 코드)
# ---------------------------------------------------------------------------

async def clarify(state: ChatState) -> dict:
    with _span("agent", "clarify", input=state.get("clarify_kind")) as st:
        if state.get("clarify_kind") == "multi_topic":
            topics = state["multi_topics"]
            log.info("chatbot_multi_topic_guard", session_id=state["session_id"], audience=state["audience"], topics=topics)
            reply = {"content": build_multi_topic_reply(state["audience"], topics), "rag_tier_cd": None,
                     "sources": [], "confidence": "HIGH", "follow_up_questions": list(topics),
                     "intent": "DISAMBIGUATE"}
            outcome = "multi_topic"
        else:
            menu = state["menu"]
            log.info("chatbot_menu_disambiguate", session_id=state["session_id"])
            reply = {"content": menu["answer"], "rag_tier_cd": None, "sources": [], "actions": menu["actions"],
                     "confidence": "HIGH", "follow_up_questions": [], "intent": "DISAMBIGUATE"}
            outcome = "menu_disambiguate"
        if st is not None:
            st.done(outcome)
    return {"reply": reply, "outcome": outcome, "store": {"tier": None, "sources_json": None}}


# ---------------------------------------------------------------------------
# 상품 추천 에이전트 (LLM 없음)
# ---------------------------------------------------------------------------

async def product_agent(state: ChatState) -> dict:
    ptype = state["product_type"]
    with _span("agent", "product_agent", agent_id="product_agent", input=ptype) as st:
        products = await call_tool("product_agent", "list_products", {"product_type": ptype})
        reply_text, product_actions = build_recommendation(ptype, products)
        log.info("chatbot_product_recommend", session_id=state["session_id"], product_type=ptype,
                 product_count=len(products))
        if st is not None:
            st.done(f"상품 {len(products)}개")
    reply = {"content": reply_text, "rag_tier_cd": "KEYWORD", "sources": [], "actions": product_actions,
             "confidence": "HIGH", "follow_up_questions": [], "intent": "RECOMMEND"}
    outcome = "recommend" if products else "recommend_empty"
    return {"reply": reply, "outcome": _rerouted(state, outcome), "store": {"tier": "KEYWORD", "sources_json": None}}


# ---------------------------------------------------------------------------
# 사기·사고 신고 에이전트 (LLM 없음, 정해진 안전 문구)
# ---------------------------------------------------------------------------

async def incident_agent(state: ChatState) -> dict:
    with _span("agent", "incident_agent", agent_id="incident_agent", input=state["message"]) as st:
        script = await call_tool("incident_agent", "get_safety_script", {})
        log.info("chatbot_fraud_report_guard", session_id=state["session_id"])
        if st is not None:
            st.done("긴급 연락처 안내")
    reply = {"content": script["answer"], "rag_tier_cd": "KEYWORD", "sources": [], "actions": script["actions"],
             "confidence": "HIGH", "follow_up_questions": [], "intent": "SAFETY"}
    return {"reply": reply, "outcome": _rerouted(state, "safety"), "store": {"tier": "KEYWORD", "sources_json": None}}


# ---------------------------------------------------------------------------
# 약관·FAQ·SOP 상담 에이전트 (RAG)
# ---------------------------------------------------------------------------

def _to_score(d: float) -> float:
    # 정규화 임베딩 — 코사인 거리 [0, 2], 실제 사용 범위 대략 [0, 1].
    return max(0.0, 1.0 - float(d))


async def faq_agent(state: ChatState) -> dict:
    msg, aud, tokens, cno = state["message"], state["audience"], state["tokens"], state["customer_no"]
    with _span("agent", "faq_agent", agent_id="faq_agent", input=msg) as st:
        out = await _faq(msg, aud, tokens, cno, state["session_id"],
                         requested=state.get("requested"), user_type=state.get("user_type") or "member")
        if st is not None:
            st.done(out["outcome"])
    return out


BUDGET_MSG = ("오늘 데모 AI 사용 한도에 닿아 지금은 AI 답을 만들 수 없어요. "
              "관련 약관 [{title}] 을 확인하시거나 내일 다시 물어봐 주세요.")
MODEL_FAIL_MSG = ("선택한 모델({label})이 지금 답을 하지 못했어요. "
                  "아래 다른 모델로 다시 물어보거나, 「자동」으로 다시 물어봐 주세요.")


async def _faq(message: str, audience: str, tokens, customer_no: int, session_id: int,
               requested: tuple[str, str] | None = None, user_type: str = "member") -> dict:
    # 쿼리 재작성 (rag-lab 실험 4) — 규칙 정규화만. LLM 재작성은 잘 맞던 질의를 흔들어 기각.
    rewritten = await call_tool("faq_agent", "rewrite_query", {"message": message})
    # audience 분기 — USER 는 USER+BOTH, ADMIN 은 USER+ADMIN+BOTH. ADMIN 은 SYNTH_SOP 거리 -0.15.
    rows = await call_tool("faq_agent", "search_knowledge", {"query": rewritten, "audience": audience})

    faq_hits = [r for r in rows if r["CATEGORY"] != "TERMS"]
    terms_hits = [r for r in rows if r["CATEGORY"] == "TERMS"]
    top_faq = faq_hits[0] if faq_hits else None
    top_terms = terms_hits[0] if terms_hits else None
    top_faq_d = float(top_faq["distance"]) if top_faq else 999.0
    top_terms_d = float(top_terms["distance"]) if top_terms else 999.0

    # 매칭 부적합 — 모든 청크 거리 > 0.70 면 자료가 질문과 무관. LLM 합성 대신 짧고 정직한 거절.
    top_dist_overall = float(rows[0]["distance"]) if rows else 999.0
    if top_dist_overall > 0.70:
        deny = (
            "관련 내부 자료를 찾지 못했어요. 질문을 더 구체적으로 입력하시거나, 관련 부서 "
            "또는 시스템 화면(예: 회원 검색·상품 카탈로그·감사 로그)에서 직접 확인해 주세요."
            if audience == "ADMIN"
            else "관련 약관·안내 자료를 찾지 못했어요. 질문을 더 구체적으로 입력하시거나, 상담원 연결을 이용해 주세요."
        )
        reply = {"content": deny, "rag_tier_cd": None, "sources": [], "confidence": "LOW", "follow_up_questions": []}
        return {"reply": reply, "outcome": "no_match", "store": {"tier": None, "sources_json": None}}

    tier: str | None
    sources: list[dict] = []
    actions: list[dict] = []
    matched_category: str | None = None
    matched_faq_id: int | None = None
    llm_log: dict | None = None
    after: dict = {}
    extra: dict = {}  # 응답에 더하는 필드: model_used / retry_models / budget_reached
    created_by = f"CUSTOMER:{customer_no}"
    # ADMIN 은 FAQ/KEYWORD 짧은 응답 대신 항상 LLM 합성(SOP 본문이 표라 그대로 내면 보고서체로 깨짐).
    force_llm = audience == "ADMIN"
    if not force_llm and top_faq is not None and top_faq_d <= 0.50:
        tier = "KEYWORD" if top_faq_d <= 0.30 else "FAQ"
        outcome = "faq_keyword" if tier == "KEYWORD" else "faq_faq"
        matched_category = top_faq["CATEGORY"]
        matched_faq_id = int(top_faq["FAQ_ID"])
        answer = top_faq["ANSWER"] or ""
        sources.append({
            "doc_token": await tokens.issue(ResourceType.DOC, f"AI_FAQ:{top_faq['FAQ_ID']}", customer_no),
            "doc_type": "FAQ",
            "doc_id": int(top_faq["FAQ_ID"]),
            "title": top_faq["QUESTION"],
            "clause": None,
            "snippet": (top_faq["ANSWER"] or "")[:120],
            "score": round(_to_score(top_faq_d), 3),
        })
        confidence = "HIGH" if top_faq_d <= 0.30 else "MEDIUM"
        actions = await call_tool("faq_agent", "suggest_actions", {
            "category": top_faq["CATEGORY"], "question": top_faq["QUESTION"], "answer": answer, "audience": audience})
    elif (top_terms is not None and top_terms_d <= 0.70) or (force_llm and rows):
        tier = "VECTOR"
        # 캐시 — VECTOR 단계만. 적중이면 LLM 스킵, doc_token 만 본인 기준 재발급. 키는 규칙 그대로(audience|정규화 질문).
        # 사용자가 모델을 직접 고르면 캐시를 쓰지도 채우지도 않는다(다른 모델 답이 나가지 않게).
        cached = get_cached(audience, message) if requested is None else None
        if cached is not None:
            cache_t0 = time.perf_counter()
            for sm in cached["sources_meta"]:
                sources.append({
                    "doc_token": await tokens.issue(ResourceType.DOC, f"AI_FAQ:{sm['doc_id']}", customer_no),
                    "doc_type": sm.get("doc_type"),
                    "doc_id": sm["doc_id"],
                    "title": sm.get("title"),
                    "clause": sm.get("clause"),
                    "snippet": sm.get("snippet"),
                    "score": sm.get("score"),
                })
            answer = cached["answer"]
            confidence = cached["confidence"]
            outcome = "vector_cache_hit"
            cache_latency_ms = max(1, int((time.perf_counter() - cache_t0) * 1000))
            llm_trace_id = uuid.uuid4().hex
            tp = _text_policy(user_type)
            llm_log = {"kind": "cache", "trace_id": llm_trace_id, "step_id": None, "args": (
                llm_trace_id, cached["model_name"], cache_latency_ms, created_by,
                cached["system_prompt"], tp(cached["user_prompt"]), tp(message),
                cached["retrieved_context_json"], tp(cached["answer"]), audience, tp(rewritten)),
                "record": calllog.CallRecord(
                    agent_id="faq_agent", provider=cached.get("provider"), model=cached["model_name"], rank=None,
                    system=cached["system_prompt"], user=cached["user_prompt"], output=cached["answer"],
                    latency_ms=cache_latency_ms, input_tokens=0, output_tokens=0, trace_id=llm_trace_id,
                    raw_question=message, rewritten=rewritten,
                    retrieved_context_json=cached["retrieved_context_json"], audience=audience,
                    cache_hit=True, created_by=created_by)}
            log.info("chatbot_cache_hit", trace_id=llm_trace_id, audience=audience, lat_ms=cache_latency_ms)
        else:
            # 캐시 없음 — 후보 청크 → LLM 1회
            top_term_rows = []
            # ADMIN: faq_hits(SYNTH_SOP+AIHUB) 우선 + TERMS 2개 / USER: TERMS 만, 0.85 에서 자름
            candidate_rows = (faq_hits[:3] + terms_hits[:2]) if force_llm else terms_hits[:3]
            for r in candidate_rows[:3]:
                if not force_llm and float(r["distance"]) > 0.85:
                    break
                top_term_rows.append(r)
                title, _, clause = (r["QUESTION"] or "").partition(" · ")
                sources.append({
                    "doc_token": await tokens.issue(ResourceType.DOC, f"AI_FAQ:{r['FAQ_ID']}", customer_no),
                    "doc_type": (r.get("CATEGORY") or "TERMS"),
                    "doc_id": int(r["FAQ_ID"]),
                    "title": title or r["QUESTION"],
                    "clause": clause or None,
                    "snippet": (r["ANSWER"] or "")[:120],
                    "score": round(_to_score(float(r["distance"])), 3),
                })
            llm_answer: str | None = None
            budget_hit = False
            failed_attempts: list[dict] | None = None
            confidence = "MEDIUM" if top_terms_d <= 0.50 else "LOW"
            try:
                context = "\n\n".join(
                    f"[{r['QUESTION']}]\n{(r['ANSWER'] or '')[:800]}" for r in top_term_rows
                )
                top_dist = float(top_term_rows[0]["distance"]) if top_term_rows else None
                system_prompt = build_system_prompt(audience, top_dist)
                user_prompt = f"질문: {message}\n\n참고 약관:\n{context}"
                t_llm_start = time.perf_counter()
                res = await ainvoke_llm("faq_agent", system_prompt, user_prompt, max_tokens=400,
                                        requested=requested, raise_on_fail=True)
                llm_latency_ms = int((time.perf_counter() - t_llm_start) * 1000)
                if res is not None:
                    llm_answer = res.text
                    extra["model_used"] = {"provider": res.provider, "model": res.model,
                                           "label": um.label(res.provider, res.model, user_type)}
                    retrieved_ctx_json = cb._retrieved_context_json(top_term_rows)
                    rec = res.record
                    if rec is not None:  # 어댑터가 만든 호출 기록에 질문·근거 칸을 더 채운다
                        rec.raw_question, rec.rewritten = message, rewritten
                        rec.retrieved_context_json, rec.audience, rec.created_by = (
                            retrieved_ctx_json, audience, created_by)
                    llm_trace_id = rec.trace_id if rec is not None else uuid.uuid4().hex
                    tp = _text_policy(user_type)
                    llm_log = {"kind": "llm", "trace_id": llm_trace_id, "step_id": res.step_id, "args": (
                        llm_trace_id, res.model, res.prompt_tokens, res.completion_tokens, llm_latency_ms,
                        created_by, system_prompt, tp(user_prompt), tp(message), retrieved_ctx_json, tp(llm_answer),
                        audience, tp(rewritten)), "record": rec}
                    after["llm_event"] = {
                        "trace_id": llm_trace_id, "model_name": res.model, "purpose_cd": "CHATBOT_RAG",
                        "prompt_tokens": res.prompt_tokens, "completion_tokens": res.completion_tokens,
                        "status_cd": "OK",
                    }
                    after["eval"] = {"trace_id": llm_trace_id, "question": message,
                                     "retrieved_docs": sources, "answer": llm_answer}
                    # 응답 캐시 — doc_token 제외 (본인별 발급이라 캐시 X). 자동일 때만 채운다.
                    if requested is None:
                        put_cached(audience, message, {
                            "answer": llm_answer,
                            "sources_meta": [{k: v for k, v in s.items() if k != "doc_token"} for s in sources],
                            "retrieved_context_json": retrieved_ctx_json,
                            "system_prompt": system_prompt,
                            "user_prompt": user_prompt,
                            "model_name": res.model,
                            "provider": res.provider,
                            "prompt_tokens": res.prompt_tokens,
                            "completion_tokens": res.completion_tokens,
                            "confidence": confidence,
                        })
            except BudgetReached:
                budget_hit = True
            except ModelFailed as mf:
                failed_attempts = mf.attempts
            except Exception:
                log.exception("llm_answer_failed")
            # (B1 수정) ADMIN 은 TERMS 없이도 VECTOR 로 오므로 top_terms 가 None 일 수 있다 → 첫 후보 제목.
            ref = top_terms or (top_term_rows[0] if top_term_rows else rows[0])
            if llm_answer:
                answer = llm_answer
                outcome = "vector_llm"
            elif budget_hit:
                answer = BUDGET_MSG.format(title=ref["QUESTION"])
                outcome = "budget_reached"
                extra["budget_reached"] = True
            elif requested is not None:
                answer = MODEL_FAIL_MSG.format(label=um.label(requested[0], requested[1], user_type))
                outcome = "model_failed"
                extra["retry_models"] = um.retry_models(user_type, failed_attempts)
            else:
                answer = f"관련 약관 [{ref['QUESTION']}] 을 확인하세요."
                outcome = "vector_llm_failed"
                extra["retry_models"] = um.retry_models(user_type, failed_attempts)
    else:
        tier = None
        answer = "관련 정보를 찾지 못했습니다. 상담원 연결을 도와드릴까요?"
        confidence = "LOW"
        outcome = "not_found"

    # 연계 질문 — 매칭 카테고리가 있으면 그 안에서, 없으면 질문 단어 overlap top-3
    follow_ups = await call_tool("faq_agent", "get_follow_ups", {
        "user_question": message, "matched_category": matched_category,
        "matched_faq_id": matched_faq_id, "audience": audience})

    reply = {"content": answer, "rag_tier_cd": tier, "sources": sources, "actions": actions,
             "confidence": confidence, "follow_up_questions": follow_ups, **extra}
    store = {"tier": tier, "sources_json": cb._sources_for_db(sources), "llm_log": llm_log}
    return {"reply": reply, "outcome": outcome, "store": store, "after": after}


def after_faq(state: ChatState) -> str:
    return "router_llm" if rt.is_ambiguous(state) else "finalize"


# ---------------------------------------------------------------------------
# 마무리 (정해진 코드) — 메시지·LLM 로그·실행 기록을 같은 연결에서
# ---------------------------------------------------------------------------

_LLM_LOG_COLS = (
    '  "TRACE_ID", "MODEL_NAME", "PURPOSE_CD", '
    '  "PROMPT_TOKENS", "COMPLETION_TOKENS", "LATENCY_MS", '
    '  "STATUS_CD", "CREATED_BY", "DELETE_YN", '
    '  "SYSTEM_PROMPT", "USER_PROMPT", "RAW_QUESTION", '
    '  "REWRITTEN_QUERY", "RETRIEVED_CONTEXT", "RESPONSE_TEXT", '
    '  "CACHE_HIT_YN", "AUDIENCE_CD"'
)
# 전환 전과 같은 값 배치. 실행 기록이 켜져 있으면 RUN_ID·STEP_ID 만 뒤에 더한다.
_LLM_LOG_CACHE_VALUES = ("($1, $2, 'CHATBOT_RAG', 0, 0, $3, 'OK', $4, 'N', "
                         "         $5, $6, $7, $11, $8::jsonb, $9, 'Y', $10{extra}) ")
_LLM_LOG_LLM_VALUES = ("($1, $2, 'CHATBOT_RAG', $3, $4, $5, 'OK', $6, 'N', "
                       "         $7, $8, $9, $13, $10::jsonb, $11, 'N', $12{extra}) ")

_MESSAGE_SQL = (
    'INSERT INTO public."AI_CHATBOT_MESSAGE" '
    '  ("SESSION_ID", "ROLE_CD", "CONTENT", "RAG_TIER_CD", '
    '   "RAG_SOURCE_IDS", "LLM_CALL_ID", "CREATED_BY", "DELETE_YN") '
    "VALUES ($1, 'ASSISTANT', $2, $3, $4::jsonb, $5, $6, 'N') "
    'RETURNING "MESSAGE_ID", "CREATED_AT"'
)


def _text_policy(user_type: str | None):
    """예전 칸(db/32 없을 때)에도 원문 저장 원칙 — 회원 내용은 비우고, 데모·관리자는 가린 원문."""
    if calllog.raw_allowed(user_type):
        return calllog.masked
    return lambda _t: None


def _llm_log_sql(kind: str, with_run: bool, nargs: int) -> str:
    extra = f", ${nargs + 1}, ${nargs + 2}" if with_run else ""
    cols = _LLM_LOG_COLS + (', "RUN_ID", "STEP_ID"' if with_run else "")
    values = (_LLM_LOG_CACHE_VALUES if kind == "cache" else _LLM_LOG_LLM_VALUES).format(extra=extra)
    return f'INSERT INTO public."AI_LLM_CALL_LOG" ({cols}) VALUES {values}RETURNING "LLM_CALL_ID"'


async def finalize(state: ChatState) -> dict:
    trace = current_trace()
    reply = state["reply"]
    store = state.get("store") or {"tier": None, "sources_json": None}
    outcome = state.get("outcome")
    route = state.get("route")
    fin = trace.add("finalize", "finalize", input=outcome) if trace is not None else None
    llm_log = store.get("llm_log")
    llm_call_id: int | None = None
    persisted = False
    with_run = trace is not None and trace_enabled()
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            rec = llm_log.get("record") if llm_log else None
            if llm_log and with_run and rec is not None and calllog.schema_v3():
                # db/32: 호출 기록 공통 칸(주인·순위·설정·오류 종류·비용…)으로. 원문은 주인 정책대로
                try:
                    async with conn.transaction():  # SAVEPOINT — 로그 실패해도 답은 나감
                        llm_call_id = await calllog.insert_call(conn, rec, trace.owner, trace.run_id)
                except Exception:
                    log.exception("llm_call_log_insert_failed", trace_id=llm_log["trace_id"])
            elif llm_log:
                args = list(llm_log["args"])
                if with_run:
                    args += [trace.run_id, llm_log.get("step_id")]
                try:
                    async with conn.transaction():  # SAVEPOINT — 로그 실패해도 답은 나감
                        llm_call_id = int(await conn.fetchval(
                            _llm_log_sql(llm_log["kind"], with_run, len(llm_log["args"])), *args))
                except Exception:
                    log.exception("llm_call_log_insert_failed", trace_id=llm_log["trace_id"])
            asst_row = await conn.fetchrow(
                _MESSAGE_SQL, state["session_id"], reply["content"], store.get("tier"),
                store.get("sources_json"), llm_call_id, f"CUSTOMER:{state['customer_no']}",
            )
            if trace is not None:
                fin.done(f"message_id={int(asst_row['MESSAGE_ID'])}")
                trace.close(status=run_status(outcome), outcome=outcome, route=route)
                if with_run:
                    try:
                        async with conn.transaction():  # SAVEPOINT — 실행 기록 실패해도 답은 나감
                            persisted = await trace.persist(conn)
                    except Exception:
                        log.exception("agent_trace_persist_failed", run_id=str(trace.run_id))
                        persisted = False

    after = state.get("after") or {}
    if after.get("llm_event"):
        from ..service import kafka as kafka_svc

        ev = dict(after["llm_event"])
        if persisted:
            ev["run_id"] = str(trace.run_id)
        await kafka_svc.send_event(kafka_svc.TOPIC_CHATBOT_LLM_CALLS, ev, key=ev["trace_id"])
    if after.get("eval"):
        asyncio.create_task(cb._evaluate_and_publish(
            **after["eval"], parent_run_id=trace.run_id if persisted else None,
            content_owner=trace.owner if trace is not None else (state.get("user_type") or "member")))

    assistant_msg = {
        "message_id": int(asst_row["MESSAGE_ID"]),
        "role_cd": "ASSISTANT",
        **reply,
        "created_at": asst_row["CREATED_AT"],
        # 더하기만 한 필드
        "route": route,
        "run_id": str(trace.run_id) if persisted else None,
    }
    return {"assistant_message": assistant_msg}

