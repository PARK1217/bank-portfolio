"""KNOWLEDGE_GAP 피드백 → FAQ 초안 큐 → 사람 승인 → AI_FAQ 반영.

챗봇 피드백 루프의 뒤 절반. 흐름:
  AI_CHATBOT_FEEDBACK (👎 + KNOWLEDGE_GAP)
    → 직전 USER 질문 묶음 (list_gap_candidates)
    → LLM 초안 작성 (generate_draft) → AI_FAQ_DRAFT INSERT (create_draft)
    → 관리자 승인(approve_draft) → AI_FAQ INSERT (STATUS=ACTIVE, SOURCE_TAG=GAP_DRAFT)
    → 증분 임베딩 스크립트(embed_missing.py) 재실행으로 벡터 색인 (비파괴, EMBEDDING IS NULL 만)

자동 임베딩은 의도적으로 안 한다 — 잘못된 자동 반영 리스크 + 임베딩 호출이 트랜잭션에
부적합. 승인 후 사람이 배치 색인하는 것이 안전.
build_embeddings.py / build_admin_embeddings.py 는 TRUNCATE/DELETE 패턴이라
승인본을 함께 날린다 — 시드 재구축 용도로만 사용.
"""

from __future__ import annotations

import json
import re

import structlog

from ..db import get_pool
from .llm import chat_completion

log = structlog.get_logger("admin_faq_draft")


# ---------------------------------------------------------------------------
# 후보 모으기 — KNOWLEDGE_GAP 👎 피드백을 그 답변의 직전 USER 질문으로 묶음
# ---------------------------------------------------------------------------

async def list_gap_candidates(
    *,
    audience_cd: str | None = None,
    limit: int = 30,
) -> dict:
    """KNOWLEDGE_GAP 👎 피드백을 (질문 텍스트 정규화 기준) 묶고 빈도순 정렬.

    Returns:
        {"items": [{"question", "count", "feedback_ids", "audience_cd", "last_at"}],
         "total": N}
    """
    args: list = []
    aud_clause = ""
    if audience_cd:
        args.append(audience_cd)
        aud_clause = f'AND fb."AUDIENCE_CD" = ${len(args)}'
    args.append(int(limit))
    limit_pos = f"${len(args)}"

    sql = f"""
        WITH gap AS (
            SELECT fb."FEEDBACK_ID", fb."MESSAGE_ID", fb."AUDIENCE_CD",
                   COALESCE(fb."UPDATED_AT", fb."CREATED_AT") AS at
            FROM public."AI_CHATBOT_FEEDBACK" fb
            WHERE fb."DELETE_YN" = 'N'
              AND fb."ISSUE_CATEGORY" = 'KNOWLEDGE_GAP'
              AND fb."RATING" = 1
              {aud_clause}
        )
        SELECT lower(trim(uq."CONTENT")) AS key,
               max(uq."CONTENT") AS question_text,
               max(g."AUDIENCE_CD") AS audience_cd,
               count(*) AS cnt,
               array_agg(g."FEEDBACK_ID" ORDER BY g.at DESC) AS feedback_ids,
               max(g.at) AS last_at
        FROM gap g
        JOIN public."AI_CHATBOT_MESSAGE" m_ans ON m_ans."MESSAGE_ID" = g."MESSAGE_ID"
        JOIN LATERAL (
            SELECT m2."CONTENT"
            FROM public."AI_CHATBOT_MESSAGE" m2
            WHERE m2."SESSION_ID" = m_ans."SESSION_ID"
              AND m2."ROLE_CD" = 'USER'
              AND m2."MESSAGE_ID" < m_ans."MESSAGE_ID"
            ORDER BY m2."MESSAGE_ID" DESC LIMIT 1
        ) uq ON true
        WHERE uq."CONTENT" IS NOT NULL AND length(trim(uq."CONTENT")) > 0
        GROUP BY lower(trim(uq."CONTENT"))
        ORDER BY cnt DESC, last_at DESC
        LIMIT {limit_pos}
    """
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, *args)

    items = [
        {
            "question": r["question_text"],
            "count": int(r["cnt"]),
            "feedback_ids": [int(x) for x in (r["feedback_ids"] or [])],
            "audience_cd": (r["audience_cd"] or "USER").strip() or "USER",
            "last_at": r["last_at"],
        }
        for r in rows
    ]
    return {"items": items, "total": len(items)}


# ---------------------------------------------------------------------------
# 초안 생성 — LLM-as-author
# ---------------------------------------------------------------------------

_DRAFT_SYSTEM = (
    "당신은 한국 은행의 FAQ 작성 전문가입니다. 사용자/직원이 답을 찾지 못해 KNOWLEDGE_GAP "
    "으로 표시한 질문 묶음을 받아 표준 FAQ 한 건을 작성합니다. "
    "반드시 JSON 한 줄만 출력하고 다른 텍스트·코드블록·설명 금지. "
    "스키마: {\"category\": str, \"question\": str, \"answer\": str}. "
    "answer 는 4~10문장, 사실에 기반한 안내, 모르는 사실을 지어내지 말 것. "
    "근거가 불확실하면 답변에 '담당 부서에 확인이 필요합니다' 라고 명시할 것."
)


async def generate_draft(
    *,
    questions: list[str],
    audience_cd: str,
) -> dict | None:
    """LLM 호출로 FAQ 초안 한 건 생성. 실패하면 None.

    FAQ 초안 에이전트(faq_draft_agent) — 노드 1개 그래프로 실행하고 실행 기록을 남긴다(entry=admin).
    저장(create_draft)·승인·반려는 이 밖의 정해진 코드와 사람이 한다.
    """
    if not questions:
        return None
    from ..agents.graph import run_single

    return await run_single(
        entry="admin", agent_id="faq_draft_agent",
        fn=lambda _inp: _generate_draft(questions=questions, audience_cd=audience_cd),
        inputs={"summary": f"FAQ 초안 — 질문 {len(questions)}건: {questions[0]}"},
        outcome_of=lambda r: ("ok", "draft") if r else ("error", "draft_failed"),
        audience=(audience_cd or "USER").upper(), user_type="admin",
        content_owner="member",  # 회원 질문 묶음이 프롬프트에 들어감 → 원문 없이 숫자·구조만
    )


async def _generate_draft(
    *,
    questions: list[str],
    audience_cd: str,
) -> dict | None:
    aud = (audience_cd or "USER").upper()
    tone_hint = (
        "고객(USER) 안내 톤 — 친절하고 간결한 문장"
        if aud == "USER"
        else "직원(ADMIN) SOP 톤 — 절차·근거·관련 규정 중심"
    )
    payload = {
        "audience": aud,
        "tone_hint": tone_hint,
        "questions": questions[:20],
    }
    user_prompt = json.dumps(payload, ensure_ascii=False)
    raw = await chat_completion(
        _DRAFT_SYSTEM, user_prompt, max_tokens=900, agent_id="faq_draft_agent"
    )
    if not raw:
        log.warning("faq_draft_llm_empty", n=len(questions))
        return None
    # JSON 한 줄 기대. 잡문 끼면 첫 {...} 추출.
    m = re.search(r"\{[\s\S]*\}", raw)
    if not m:
        log.warning("faq_draft_no_json", raw_head=raw[:120])
        return None
    try:
        obj = json.loads(m.group(0))
    except Exception:
        log.exception("faq_draft_json_parse_failed", raw_head=raw[:120])
        return None
    cat = (obj.get("category") or "").strip()[:50] or "기타"
    q = (obj.get("question") or "").strip()
    a = (obj.get("answer") or "").strip()
    if not q or not a:
        log.warning("faq_draft_missing_fields", obj_keys=list(obj.keys()))
        return None
    return {"category": cat, "question": q, "answer": a}


# ---------------------------------------------------------------------------
# 초안 영구화·조회·승인·반려
# ---------------------------------------------------------------------------

async def create_draft(
    *,
    audience_cd: str,
    feedback_ids: list[int],
    questions: list[str],
    employee_no: str | None = None,
) -> dict | None:
    """LLM 으로 초안 생성 후 AI_FAQ_DRAFT INSERT. 실패 시 None."""
    aud = (audience_cd or "USER").upper()[:8]
    drafted = await generate_draft(questions=questions, audience_cd=aud)
    if drafted is None:
        return None
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            'INSERT INTO public."AI_FAQ_DRAFT" ('
            '  "CATEGORY", "QUESTION", "ANSWER", "AUDIENCE_CD", "SOURCE_TAG", '
            '  "STATUS_CD", "SOURCE_FEEDBACK_IDS", "SOURCE_QUESTIONS", '
            '  "GENERATED_BY", "CREATED_BY"'
            ") VALUES ($1,$2,$3,$4,'GAP_DRAFT','PENDING',$5::jsonb,$6::jsonb,$7,$8) "
            'RETURNING "DRAFT_ID", "CREATED_AT"',
            drafted["category"],
            drafted["question"],
            drafted["answer"],
            aud,
            json.dumps(list(feedback_ids or [])),
            json.dumps(list(questions or []), ensure_ascii=False),
            "chat_completion",
            employee_no,
        )
    log.info(
        "faq_draft_created",
        draft_id=int(row["DRAFT_ID"]),
        audience=aud,
        n_questions=len(questions),
        n_feedback=len(feedback_ids or []),
    )
    return {
        "draft_id": int(row["DRAFT_ID"]),
        "created_at": row["CREATED_AT"],
        "status_cd": "PENDING",
        "audience_cd": aud,
        **drafted,
    }


def _row_to_draft(r) -> dict:
    sfi = r["SOURCE_FEEDBACK_IDS"]
    sq = r["SOURCE_QUESTIONS"]
    if isinstance(sfi, str):
        try:
            sfi = json.loads(sfi)
        except Exception:
            sfi = None
    if isinstance(sq, str):
        try:
            sq = json.loads(sq)
        except Exception:
            sq = None
    return {
        "draft_id": int(r["DRAFT_ID"]),
        "category": r["CATEGORY"],
        "question": r["QUESTION"],
        "answer": r["ANSWER"],
        "audience_cd": (r["AUDIENCE_CD"] or "USER").strip() or "USER",
        "status_cd": r["STATUS_CD"],
        "source_feedback_ids": sfi,
        "source_questions": sq,
        "generated_by": r["GENERATED_BY"],
        "review_note": r["REVIEW_NOTE"],
        "reviewed_by": r["REVIEWED_BY"],
        "reviewed_at": r["REVIEWED_AT"],
        "approved_faq_id": int(r["APPROVED_FAQ_ID"]) if r["APPROVED_FAQ_ID"] is not None else None,
        "created_at": r["CREATED_AT"],
    }


async def list_drafts(
    *,
    status_cd: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    where = ["\"DELETE_YN\" = 'N'"]
    args: list = []
    if status_cd:
        args.append(status_cd)
        where.append(f'"STATUS_CD" = ${len(args)}')
    where_sql = "WHERE " + " AND ".join(where)
    pool = get_pool()
    async with pool.acquire() as conn:
        total = await conn.fetchval(
            f'SELECT count(*) FROM public."AI_FAQ_DRAFT" {where_sql}',
            *args,
        )
        rows = await conn.fetch(
            f'SELECT "DRAFT_ID", "CATEGORY", "QUESTION", "ANSWER", "AUDIENCE_CD", '
            f'       "STATUS_CD", "SOURCE_FEEDBACK_IDS", "SOURCE_QUESTIONS", '
            f'       "GENERATED_BY", "REVIEW_NOTE", "REVIEWED_BY", "REVIEWED_AT", '
            f'       "APPROVED_FAQ_ID", "CREATED_AT" '
            f'FROM public."AI_FAQ_DRAFT" {where_sql} '
            f'ORDER BY "CREATED_AT" DESC, "DRAFT_ID" DESC '
            f'LIMIT {int(limit)} OFFSET {int(offset)}',
            *args,
        )
    return {
        "items": [_row_to_draft(r) for r in rows],
        "total": int(total or 0),
    }


async def get_draft(draft_id: int) -> dict | None:
    pool = get_pool()
    async with pool.acquire() as conn:
        r = await conn.fetchrow(
            'SELECT "DRAFT_ID", "CATEGORY", "QUESTION", "ANSWER", "AUDIENCE_CD", '
            '       "STATUS_CD", "SOURCE_FEEDBACK_IDS", "SOURCE_QUESTIONS", '
            '       "GENERATED_BY", "REVIEW_NOTE", "REVIEWED_BY", "REVIEWED_AT", '
            '       "APPROVED_FAQ_ID", "CREATED_AT" '
            'FROM public."AI_FAQ_DRAFT" WHERE "DRAFT_ID" = $1 AND "DELETE_YN" = \'N\'',
            draft_id,
        )
    return _row_to_draft(r) if r else None


async def approve_draft(
    draft_id: int,
    employee_no: str | None,
    *,
    category: str | None = None,
    question: str | None = None,
    answer: str | None = None,
    audience_cd: str | None = None,
) -> dict | None:
    """승인: (인자 우선, 없으면 draft 원본) 값으로 AI_FAQ INSERT + DRAFT 상태 APPROVED.

    임베딩(EMBEDDING vector) 은 NULL — 별도 스크립트로 재색인 필요.
    이미 처리된 초안이면 {"already": status} 반환.
    """
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            r = await conn.fetchrow(
                'SELECT "CATEGORY", "QUESTION", "ANSWER", "AUDIENCE_CD", '
                '       "STATUS_CD", "APPROVED_FAQ_ID" '
                'FROM public."AI_FAQ_DRAFT" '
                'WHERE "DRAFT_ID" = $1 AND "DELETE_YN" = \'N\' FOR UPDATE',
                draft_id,
            )
            if r is None:
                return None
            if r["STATUS_CD"] != "PENDING":
                return {
                    "draft_id": draft_id,
                    "already": r["STATUS_CD"],
                    "approved_faq_id": int(r["APPROVED_FAQ_ID"]) if r["APPROVED_FAQ_ID"] is not None else None,
                }
            cat = ((category or r["CATEGORY"]) or "기타").strip()[:50]
            q = ((question or r["QUESTION"]) or "").strip()
            a = ((answer or r["ANSWER"]) or "").strip()
            aud = ((audience_cd or r["AUDIENCE_CD"]) or "USER").strip().upper()[:8]
            if not q or not a:
                return {"draft_id": draft_id, "error": "question/answer empty"}
            faq_id = await conn.fetchval(
                'INSERT INTO public."AI_FAQ" ('
                '  "CATEGORY", "QUESTION", "ANSWER", "AUDIENCE_CD", '
                '  "SOURCE_TAG", "STATUS_CD", "CREATED_BY"'
                ") VALUES ($1,$2,$3,$4,'GAP_DRAFT','ACTIVE',$5) "
                'RETURNING "FAQ_ID"',
                cat, q, a, aud, employee_no,
            )
            await conn.execute(
                'UPDATE public."AI_FAQ_DRAFT" SET '
                '  "STATUS_CD" = \'APPROVED\', '
                '  "REVIEWED_BY" = $1, "REVIEWED_AT" = NOW(), '
                '  "APPROVED_FAQ_ID" = $2, '
                '  "CATEGORY" = $3, "QUESTION" = $4, "ANSWER" = $5, "AUDIENCE_CD" = $6, '
                '  "UPDATED_AT" = NOW(), "UPDATED_BY" = $1 '
                'WHERE "DRAFT_ID" = $7',
                employee_no, int(faq_id), cat, q, a, aud, draft_id,
            )
    log.info("faq_draft_approved", draft_id=draft_id, faq_id=int(faq_id), by=employee_no)
    return {"draft_id": draft_id, "approved_faq_id": int(faq_id), "status_cd": "APPROVED"}


async def reject_draft(
    draft_id: int,
    employee_no: str | None,
    *,
    note: str | None = None,
) -> dict | None:
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            r = await conn.fetchrow(
                'SELECT "STATUS_CD" FROM public."AI_FAQ_DRAFT" '
                'WHERE "DRAFT_ID" = $1 AND "DELETE_YN" = \'N\' FOR UPDATE',
                draft_id,
            )
            if r is None:
                return None
            if r["STATUS_CD"] != "PENDING":
                return {"draft_id": draft_id, "already": r["STATUS_CD"]}
            await conn.execute(
                'UPDATE public."AI_FAQ_DRAFT" SET '
                '  "STATUS_CD" = \'REJECTED\', '
                '  "REVIEWED_BY" = $1, "REVIEWED_AT" = NOW(), '
                '  "REVIEW_NOTE" = $2, '
                '  "UPDATED_AT" = NOW(), "UPDATED_BY" = $1 '
                'WHERE "DRAFT_ID" = $3',
                employee_no, note, draft_id,
            )
    log.info("faq_draft_rejected", draft_id=draft_id, by=employee_no, note=note)
    return {"draft_id": draft_id, "status_cd": "REJECTED"}
