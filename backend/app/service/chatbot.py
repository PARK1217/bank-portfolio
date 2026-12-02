"""챗봇 3-tier RAG 백엔드 — CB-001/002/003/005/007.

설계 (가이드 §3.7): 한국어 임베딩 + pgvector 코사인 거리로 RAG.
- Tier 1 (KEYWORD): FAQ 카테고리 + 코사인 거리 ≤ 0.30 (score ≥ 0.70)
- Tier 2 (FAQ):     FAQ 카테고리 + 코사인 거리 ≤ 0.50 (score 0.50~0.70)
- Tier 3 (VECTOR):  TERMS 카테고리 또는 거리 ≤ 0.70 (score ≥ 0.30) + LLM 답변 합성
- 그 외: "관련 정보를 찾지 못했습니다." (confidence=LOW)

인덱싱:
    `python -m app.scripts.build_embeddings` → `data/*.md` 청크 → `AI_FAQ`(vector(768)).
질의 시:
    `jhgan/ko-sroberta-multitask` 로 쿼리 임베딩 → `AI_FAQ` `<=>` top-k.

list_faq / search_terms 는 in-memory 코퍼스 (단순 목록·문자열 매칭, 시연용).
세션/메시지는 AI_CHATBOT_SESSION / AI_CHATBOT_MESSAGE(v53) 에 영구화.
RAG_SOURCE_IDS jsonb 에 sources 메타(doc_type/doc_id/title/clause/snippet/score) 저장 —
get_session 응답 시 doc_token 은 본인 검증 후 재발급.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import TypedDict

import structlog

from ..db import get_pool
from ..errors import E_NOT_FOUND
from ..exceptions import NotFoundError
from .token import ResourceType, TokenService

log = structlog.get_logger("chatbot")


# ---------------------------------------------------------------------------
# 임베딩 모델 — lazy singleton (첫 호출 시 ~수 초 로드, 모델은 ~400MB)
# ---------------------------------------------------------------------------

_EMBED_MODEL = None
_EMBED_MODEL_NAME = "jhgan/ko-sroberta-multitask"


def _get_embed_model():
    global _EMBED_MODEL
    if _EMBED_MODEL is None:
        from sentence_transformers import SentenceTransformer  # 지연 import (시작 시간 단축)

        _EMBED_MODEL = SentenceTransformer(_EMBED_MODEL_NAME)
    return _EMBED_MODEL


def _vec_literal(vec) -> str:
    return "[" + ",".join(f"{float(x):.6f}" for x in vec) + "]"


# Kafka `chatbot.llm.calls` 컨슈머 핸들러는 `llm_log.handle_llm_call` 에 위임.
# main.py 가 historically `chatbot.handle_llm_call_trace` 이름으로 import 하므로 alias 유지.
from .llm_log import handle_llm_call as handle_llm_call_trace  # noqa: E402,F401


def _embed_query(text: str) -> str:
    """쿼리 텍스트 → pgvector 텍스트 리터럴 (정규화·L2)."""
    model = _get_embed_model()
    emb = model.encode([text], normalize_embeddings=True)[0]
    return _vec_literal(emb)


class FaqEntry(TypedDict):
    faq_id: int
    category: str
    question: str
    answer: str


class TermsClause(TypedDict):
    terms_id: int
    title: str
    clause: str
    body: str


# Module-level 캐시 — 앱 시작 시 load_corpora() 로 채움.
_FAQ_CORPUS: list[FaqEntry] = []
_TERMS_CORPUS: list[TermsClause] = []
_FEEDBACK_LOG: list[dict] = []


def _sources_for_db(sources: list[dict]) -> str:
    """RAG_SOURCE_IDS jsonb 에 저장할 메타 직렬화. doc_token 제외(재발급 가능)."""
    keep = []
    for s in sources:
        keep.append({
            "doc_type": s.get("doc_type"),
            "doc_id": s.get("doc_id"),
            "title": s.get("title"),
            "clause": s.get("clause"),
            "snippet": s.get("snippet"),
            "score": s.get("score"),
        })
    return json.dumps(keep, ensure_ascii=False)


_TOKEN_RE = re.compile(r"[A-Za-z가-힣0-9]+")
_CAT_RE = re.compile(r"^## \d+\. ([A-Z_]+) —")
_Q_RE = re.compile(r"^### Q(\d+)\.\s*(.+)$")


def _tokenize(s: str) -> set[str]:
    return {t.lower() for t in _TOKEN_RE.findall(s) if len(t) >= 2}


def _score(query: set[str], doc_text: str) -> float:
    doc = _tokenize(doc_text)
    if not query or not doc:
        return 0.0
    return len(query & doc) / len(query)


# ---------------------------------------------------------------------------
# 코퍼스 파싱
# ---------------------------------------------------------------------------

def _parse_faq(path: Path) -> list[FaqEntry]:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    entries: list[FaqEntry] = []
    category = "OTHER"
    current_q: tuple[int, str] | None = None
    answer_buf: list[str] = []

    def _flush():
        if current_q is not None:
            entries.append(FaqEntry(
                faq_id=current_q[0],
                category=category,
                question=current_q[1],
                answer=" ".join(answer_buf).strip(),
            ))

    for raw in text.splitlines():
        line = raw.rstrip()
        m = _CAT_RE.match(line)
        if m:
            _flush()
            current_q = None
            answer_buf = []
            category = m.group(1)
            continue
        m = _Q_RE.match(line)
        if m:
            _flush()
            current_q = (int(m.group(1)), m.group(2).strip())
            answer_buf = []
            continue
        if current_q is None:
            continue
        stripped = line.strip()
        if stripped.startswith("**A.**"):
            answer_buf.append(stripped.replace("**A.**", "").strip())
        elif stripped.startswith("- 카테고리"):
            continue
        elif stripped and not stripped.startswith("---") and not stripped.startswith("#"):
            answer_buf.append(stripped)
    _flush()
    return entries


def _parse_terms(dir_path: Path) -> list[TermsClause]:
    if not dir_path.exists():
        return []
    clauses: list[TermsClause] = []
    for i, p in enumerate(sorted(dir_path.glob("*.md"))):
        if p.name.lower().startswith("readme"):
            continue
        lines = p.read_text(encoding="utf-8").splitlines()
        if not lines:
            continue
        # YAML frontmatter (`---` ~ `---`) 스킵.
        body_start = 0
        if lines and lines[0].strip() == "---":
            for j in range(1, len(lines)):
                if lines[j].strip() == "---":
                    body_start = j + 1
                    break
        # 본문에서 첫 `# 제목` 찾기.
        title = p.stem
        title_idx = body_start
        for j in range(body_start, len(lines)):
            if lines[j].startswith("# ") and not lines[j].startswith("## "):
                title = lines[j].lstrip("# ").strip() or title
                title_idx = j + 1
                break
        terms_id = i + 1
        current_clause: str | None = None
        body_buf: list[str] = []
        for raw in lines[title_idx:]:
            if raw.startswith("## "):
                if current_clause is not None:
                    clauses.append(TermsClause(
                        terms_id=terms_id,
                        title=title,
                        clause=current_clause,
                        body="\n".join(body_buf).strip(),
                    ))
                current_clause = raw.lstrip("# ").strip()
                body_buf = []
            elif current_clause is not None:
                body_buf.append(raw)
        if current_clause is not None:
            clauses.append(TermsClause(
                terms_id=terms_id, title=title,
                clause=current_clause, body="\n".join(body_buf).strip(),
            ))
    return clauses


def load_corpora(data_dir: Path) -> None:
    """앱 시작 시 1회 호출."""
    global _FAQ_CORPUS, _TERMS_CORPUS
    _FAQ_CORPUS = _parse_faq(data_dir / "seed-faq.md")
    _TERMS_CORPUS = _parse_terms(data_dir / "seed-terms")


def corpora_stats() -> dict[str, int]:
    return {"faq": len(_FAQ_CORPUS), "terms_clauses": len(_TERMS_CORPUS)}


# ---------------------------------------------------------------------------
# 메시지 전송 (3-tier 매칭)
# ---------------------------------------------------------------------------

# 욕설·비속어 사전 (한국어 일반 + 영어 흔한 욕). RAG 거치지 않고 짧게 거절.
_PROFANITY = re.compile(
    r"(씨발|시발|개새|좆|존나|병신|등신|니애미|니애비|fuck|shit|asshole|bitch|"
    r"바보(야|아|냐)|멍청이|꺼져|닥쳐|꺼지|죽어|개같|좇같)",
    re.IGNORECASE,
)

# 단순 인사·잡담 패턴 — RAG 매칭 부적합이므로 짧게 응답.
_GREETING = re.compile(r"^(안녕|하이|hi|hello|반가|좋은\s*(아침|오후|저녁)|어디|뭐해|졸려|배고파)", re.IGNORECASE)
_TINY = re.compile(r"^[\s.?!ㅋㅎㅠ]+$|^.{1,3}$")  # 3자 이하 또는 ㅋㅋ/ㅎㅎ/?? 만


def _early_reply(message: str, audience: str) -> str | None:
    """RAG 검색 전 짧은 가드. None 반환 시 정상 RAG 흐름. 문자열 반환 시 즉시 응답.

    가드 1) 욕설·비속어 → 정중 거절
    가드 2) 단순 인사·잡담 → 한 줄 안내
    가드 3) 3자 이하 단답·이모지만 → 다시 질문 유도
    """
    txt = (message or "").strip()
    if not txt:
        return "내용을 입력해 주세요."
    if _PROFANITY.search(txt):
        return (
            "부적절한 표현이 감지되어 답변할 수 없어요. 업무 관련 질문을 정확히 입력해 주세요. "
            "본 대화 내용은 감사 로그에 기록됩니다."
        )
    if _TINY.match(txt):
        if audience == "ADMIN":
            return "업무 관련 질문을 한 문장으로 입력해 주세요. 예) 의심거래 보고 절차"
        return "궁금한 점을 한 문장으로 알려주세요. 예) 이체 한도는 어떻게 바꾸나요?"
    if _GREETING.match(txt) and len(txt) < 12:
        if audience == "ADMIN":
            return "안녕하세요. 업무 관련 질문이 있으면 입력해 주세요. (예: 의심거래 보고 절차)"
        return "안녕하세요. 어떤 도움이 필요하신가요? (예: 이체 한도 변경 방법)"
    return None


def _retrieved_context_json(rows) -> str:
    """AI_LLM_CALL_LOG.RETRIEVED_CONTEXT 적재용 jsonb 직렬화.

    pgvector top-k 청크 메타를 rank 순서 그대로 배열로. 본문은 800자까지
    (chat_send 가 LLM 컨텍스트에 넣는 절단 길이와 동일) — 사후 재현 시 동일
    프롬프트 복원 가능.
    """
    items = []
    for rank, r in enumerate(rows, start=1):
        items.append({
            "rank": rank,
            "faq_id": int(r["FAQ_ID"]),
            "category": r.get("CATEGORY") or "",
            "question": r.get("QUESTION") or "",
            "audience_cd": r.get("AUDIENCE_CD") or "",
            "source_tag": r.get("SOURCE_TAG") or "",
            "distance": round(float(r["distance"]), 6),
            "snippet": (r.get("ANSWER") or "")[:800],
        })
    return json.dumps(items, ensure_ascii=False)


async def chat_send(
    customer_no: int,
    message: str,
    session_id: int | None,
    tokens: TokenService,
    audience: str = "USER",
    model: dict | None = None,
) -> dict:
    """audience='USER' (고객 페이지) 또는 'ADMIN' (관리자 콘솔).

    audience='USER' → AUDIENCE_CD IN ('USER','BOTH') 검색 + 고객 톤 system prompt
    audience='ADMIN' → AUDIENCE_CD IN ('USER','ADMIN','BOTH') 전부 + 직원 SOP 톤 system prompt
    customer_no 는 ADMIN 호출의 경우 employee_no 매핑이라 의미가 다르지만, 동일 컬럼 재활용.
    """
    # 사용자가 고른 답변 모델 — 관리자가 허용한 것만(고객 화면은 싼 모델만). 허용 안 된 모델이면 저장 전에 거절.
    from ..agents.user_models import resolve, user_type_of

    user_type = user_type_of(customer_no, audience)
    requested = resolve(model, user_type)  # PermissionError → API 403

    # Phoenix RAG 트리(RETRIEVER → LLM)는 LangChain 자동 계측이 그린다 (observability.py).
    pool = get_pool()

    # 세션 확보 — 기존 세션 본인 확인 또는 신규 INSERT
    async with pool.acquire() as conn:
        if session_id is not None:
            owner = await conn.fetchval(
                'SELECT "CUSTOMER_NO" FROM public."AI_CHATBOT_SESSION" '
                'WHERE "SESSION_ID" = $1 '
                "  AND (\"DELETE_YN\" IS NULL OR \"DELETE_YN\" = 'N')",
                session_id,
            )
            if owner is None or int(owner) != int(customer_no):
                session_id = None
        if session_id is None:
            session_id = await conn.fetchval(
                'INSERT INTO public."AI_CHATBOT_SESSION" '
                '  ("CUSTOMER_NO", "STATUS_CD", "CREATED_BY", "DELETE_YN") '
                "VALUES ($1, 'ACTIVE', $2, 'N') "
                'RETURNING "SESSION_ID"',
                customer_no,
                f"CUSTOMER:{customer_no}",
            )
        # USER 메시지 INSERT (응답 메타 채우기 위해 row 받아옴)
        user_row = await conn.fetchrow(
            'INSERT INTO public."AI_CHATBOT_MESSAGE" '
            '  ("SESSION_ID", "ROLE_CD", "CONTENT", "CREATED_BY", "DELETE_YN") '
            "VALUES ($1, 'USER', $2, $3, 'N') "
            'RETURNING "MESSAGE_ID", "CREATED_AT"',
            session_id,
            message,
            f"CUSTOMER:{customer_no}",
        )
    user_msg = {
        "message_id": int(user_row["MESSAGE_ID"]),
        "role_cd": "USER",
        "content": message,
        "rag_tier_cd": None,
        "sources": [],
        "confidence": None,
        "created_at": user_row["CREATED_AT"],
    }

    # 그 뒤는 에이전트 그래프(app/agents/graph.py): 앞단 가드 → 안내 에이전트 → 기능 에이전트 → 마무리.
    # 분기 순서·문구·tier·intent 는 전환 전과 같고, 응답에는 route·run_id 만 더해진다.
    from ..agents.graph import run_chat

    assistant_msg = await run_chat(
        customer_no=customer_no, message=message, audience=audience,
        session_id=session_id, tokens=tokens, requested=requested, user_type=user_type,
    )
    return {"session_id": session_id, "user_message": user_msg, "assistant_message": assistant_msg}

# ---------------------------------------------------------------------------
# FAQ 목록 / 약관 검색 / 출처 조회 / 피드백
# ---------------------------------------------------------------------------

async def list_sessions(customer_no: int, *, q: str | None = None) -> list[dict]:
    """본인의 챗봇 세션 목록 — SCR-CB-004 history 화면용.

    AI_CHATBOT_SESSION + 마지막 ASSISTANT/첫 USER 메시지 LATERAL 조인 +
    메시지 개수 집계 + q 부분일치 필터.
    """
    pool = get_pool()
    args: list = [customer_no]
    where_extra = ""
    if q:
        needle = q.strip()
        if needle:
            args.append(f"%{needle}%")
            i = len(args)
            where_extra = (
                f" AND EXISTS (SELECT 1 FROM public.\"AI_CHATBOT_MESSAGE\" mm "
                f' WHERE mm."SESSION_ID" = s."SESSION_ID" '
                f"   AND (mm.\"DELETE_YN\" IS NULL OR mm.\"DELETE_YN\" = 'N') "
                f' AND mm."CONTENT" ILIKE ${i})'
            )
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            'SELECT s."SESSION_ID", s."STARTED_AT", s."ENDED_AT", '
            '       s."STATUS_CD", '
            '       last_a."CONTENT" AS last_content, '
            '       first_u."CONTENT" AS first_user_content, '
            '       COALESCE(cnt."n", 0) AS message_count '
            'FROM public."AI_CHATBOT_SESSION" s '
            'LEFT JOIN LATERAL ('
            '  SELECT "CONTENT" FROM public."AI_CHATBOT_MESSAGE" '
            '  WHERE "SESSION_ID" = s."SESSION_ID" '
            "    AND \"ROLE_CD\" = 'ASSISTANT' "
            "    AND (\"DELETE_YN\" IS NULL OR \"DELETE_YN\" = 'N') "
            '  ORDER BY "CREATED_AT" DESC, "MESSAGE_ID" DESC LIMIT 1'
            ') last_a ON TRUE '
            'LEFT JOIN LATERAL ('
            '  SELECT "CONTENT" FROM public."AI_CHATBOT_MESSAGE" '
            '  WHERE "SESSION_ID" = s."SESSION_ID" '
            "    AND \"ROLE_CD\" = 'USER' "
            "    AND (\"DELETE_YN\" IS NULL OR \"DELETE_YN\" = 'N') "
            '  ORDER BY "CREATED_AT" ASC, "MESSAGE_ID" ASC LIMIT 1'
            ') first_u ON TRUE '
            'LEFT JOIN LATERAL ('
            '  SELECT count(*) AS n FROM public."AI_CHATBOT_MESSAGE" '
            '  WHERE "SESSION_ID" = s."SESSION_ID" '
            "    AND (\"DELETE_YN\" IS NULL OR \"DELETE_YN\" = 'N')"
            ') cnt ON TRUE '
            'WHERE s."CUSTOMER_NO" = $1 '
            "  AND (s.\"DELETE_YN\" IS NULL OR s.\"DELETE_YN\" = 'N') "
            f"{where_extra} "
            'ORDER BY s."STARTED_AT" DESC, s."SESSION_ID" DESC',
            *args,
        )
    out = []
    for r in rows:
        last = r["last_content"]
        first_u = r["first_user_content"]
        out.append({
            "session_id": int(r["SESSION_ID"]),
            "started_at": r["STARTED_AT"],
            "ended_at": r["ENDED_AT"],
            "status_cd": r["STATUS_CD"] or "ACTIVE",
            "last_message_snippet": (last[:120] if last else None),
            "first_user_snippet": (first_u[:120] if first_u else None),
            "message_count": int(r["message_count"] or 0),
        })
    return out


async def get_session(
    customer_no: int, session_id: int, tokens: TokenService
) -> dict:
    """세션 상세 — 본인 검증 후 messages 전체 반환. sources doc_token 재발급."""
    pool = get_pool()
    async with pool.acquire() as conn:
        owner = await conn.fetchval(
            'SELECT "CUSTOMER_NO" FROM public."AI_CHATBOT_SESSION" '
            'WHERE "SESSION_ID" = $1 '
            "  AND (\"DELETE_YN\" IS NULL OR \"DELETE_YN\" = 'N')",
            session_id,
        )
        if owner is None or int(owner) != int(customer_no):
            raise NotFoundError(E_NOT_FOUND, "세션을 찾을 수 없습니다.")
        rows = await conn.fetch(
            'SELECT "MESSAGE_ID", "ROLE_CD", "CONTENT", "RAG_TIER_CD", '
            '       "RAG_SOURCE_IDS", "CREATED_AT" '
            'FROM public."AI_CHATBOT_MESSAGE" '
            'WHERE "SESSION_ID" = $1 '
            "  AND (\"DELETE_YN\" IS NULL OR \"DELETE_YN\" = 'N') "
            'ORDER BY "CREATED_AT", "MESSAGE_ID"',
            session_id,
        )
    messages = []
    for r in rows:
        raw_src = r["RAG_SOURCE_IDS"]
        if isinstance(raw_src, str):
            try:
                raw_src = json.loads(raw_src)
            except Exception:
                raw_src = []
        sources: list[dict] = []
        for s in raw_src or []:
            doc_id = s.get("doc_id")
            if doc_id is None:
                continue
            sources.append({
                "doc_token": await tokens.issue(
                    ResourceType.DOC, f"AI_FAQ:{doc_id}", customer_no
                ),
                "doc_type": s.get("doc_type") or "FAQ",
                "title": s.get("title") or "",
                "clause": s.get("clause"),
                "snippet": s.get("snippet") or "",
                "score": s.get("score"),
            })
        messages.append({
            "message_id": int(r["MESSAGE_ID"]),
            "role_cd": r["ROLE_CD"],
            "content": r["CONTENT"] or "",
            "rag_tier_cd": r["RAG_TIER_CD"],
            "sources": sources,
            "confidence": None,
            "follow_up_questions": [],
            "created_at": r["CREATED_AT"],
        })
    return {
        "session_id": int(session_id),
        "messages": messages,
    }


def list_faq(category: str | None) -> list[dict]:
    items = _FAQ_CORPUS if category is None else [
        f for f in _FAQ_CORPUS if f["category"] == category
    ]
    return [
        {
            "faq_id": f["faq_id"],
            "category": f["category"],
            "question": f["question"],
            "answer_snippet": f["answer"][:120],
            "hit_count": 0,
        }
        for f in items
    ]


async def search_terms(
    query: str, tokens: TokenService, customer_no: int
) -> list[dict]:
    q = _tokenize(query)
    scored = [
        (_score(q, c["clause"] + " " + c["body"][:500]), c) for c in _TERMS_CORPUS
    ]
    scored = [(s, c) for s, c in scored if s > 0]
    scored.sort(key=lambda x: x[0], reverse=True)
    out = []
    for s, c in scored[:10]:
        out.append({
            "doc_token": await tokens.issue(
                ResourceType.DOC,
                f"TERMS:{c['terms_id']}:{c['clause']}",
                customer_no,
            ),
            "terms_id": c["terms_id"],
            "title": c["title"],
            "clause": c["clause"],
            "snippet": c["body"][:200],
            "score": round(s, 3),
        })
    return out


async def get_source(
    doc_token: str, tokens: TokenService, customer_no: int
) -> dict:
    p = await tokens.resolve(
        doc_token, customer_no, expected_type=ResourceType.DOC
    )
    if p is None:
        raise NotFoundError(E_NOT_FOUND, "출처를 찾을 수 없습니다.")
    parts = p.resource_id.split(":", 2)
    kind = parts[0]
    if kind == "TERMS":
        terms_id = int(parts[1])
        clause_filter = parts[2] if len(parts) >= 3 else None
        matches = [c for c in _TERMS_CORPUS if c["terms_id"] == terms_id]
        if not matches:
            raise NotFoundError(E_NOT_FOUND, "약관을 찾을 수 없습니다.")
        title = matches[0]["title"]
        clauses = [
            {"clause": c["clause"], "body": c["body"]}
            for c in matches
            if clause_filter is None or c["clause"] == clause_filter
        ]
        return {
            "doc_token": doc_token,
            "terms_id": terms_id,
            "title": title,
            "version": 1,
            "effective_date": "20260101",
            "clauses": clauses,
        }
    if kind == "FAQ":
        faq_id = int(parts[1])
        f = next((x for x in _FAQ_CORPUS if x["faq_id"] == faq_id), None)
        if f is None:
            raise NotFoundError(E_NOT_FOUND, "FAQ를 찾을 수 없습니다.")
        return {
            "doc_token": doc_token,
            "terms_id": 0,
            "title": f["question"],
            "version": 1,
            "effective_date": "20260101",
            "clauses": [{"clause": "답변", "body": f["answer"]}],
        }
    if kind == "AI_FAQ":
        # 벡터 검색 결과 토큰 — AI_FAQ 통합 인덱스에서 DB 조회.
        faq_id = int(parts[1])
        pool = get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                'SELECT "CATEGORY", "QUESTION", "ANSWER" FROM public."AI_FAQ" '
                'WHERE "FAQ_ID" = $1 AND "STATUS_CD" = \'ACTIVE\'',
                faq_id,
            )
        if row is None:
            raise NotFoundError(E_NOT_FOUND, "출처를 찾을 수 없습니다.")
        is_terms = row["CATEGORY"] == "TERMS"
        if is_terms:
            title, _, clause = (row["QUESTION"] or "").partition(" · ")
        else:
            title, clause = row["QUESTION"] or "", "답변"
        return {
            "doc_token": doc_token,
            "terms_id": faq_id if is_terms else 0,
            "title": title or row["QUESTION"] or "",
            "version": 1,
            "effective_date": "20260101",
            "clauses": [{"clause": clause or "답변", "body": row["ANSWER"] or ""}],
        }
    raise NotFoundError(E_NOT_FOUND, "출처를 찾을 수 없습니다.")


def submit_feedback(message_id: int, rating: int, comment: str | None) -> None:
    _FEEDBACK_LOG.append({
        "message_id": message_id,
        "rating": rating,
        "comment": comment,
        "at": datetime.now().isoformat(),
    })


def feedback_count() -> int:
    return len(_FEEDBACK_LOG)


async def _evaluate_and_publish(
    *,
    trace_id: str,
    question: str,
    retrieved_docs: list[dict],
    answer: str,
    parent_run_id=None,
    content_owner: str | None = None,
) -> None:
    """RAG 응답 품질 평가 → Kafka 발행 (백그라운드 fire-and-forget).

    LLM-as-judge 3번 호출이라 3~6초 소요 — 사용자 응답 흐름과 분리.
    실패해도 메인 흐름 영향 없음.
    """
    try:
        from .rag_evaluator import evaluate_rag
        from . import kafka as kafka_svc

        scores = await evaluate_rag(
            question=question, retrieved_docs=retrieved_docs, answer=answer,
            parent_run_id=parent_run_id, content_owner=content_owner,
        )
        await kafka_svc.send_event(
            kafka_svc.TOPIC_CHATBOT_RAG_EVALS,
            {
                "trace_id": trace_id,
                "question": question,
                "retrieved_docs": retrieved_docs,
                "answer": answer,
                "faithfulness": scores.get("faithfulness"),
                "answer_relevancy": scores.get("answer_relevancy"),
                "context_precision": scores.get("context_precision"),
                "context_recall": scores.get("context_recall"),
            },
            key=trace_id,
        )
    except Exception:
        log.exception("rag_eval_publish_failed", trace_id=trace_id)
