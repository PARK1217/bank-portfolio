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

import asyncio
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import TypedDict

import structlog

from ..db import get_pool
from ..errors import E_NOT_FOUND
from ..exceptions import NotFoundError
from ..observability import get_tracer
from .chatbot_actions import actions_for
from .chatbot_authz_guard import detect_authz_violation
from .chatbot_offscope_guard import detect_offscope
from .chatbot_query_rewrite import normalize_query
from .chatbot_cache import get_cached, put_cached
from .chatbot_fraud_guard import detect_fraud_report
from .chatbot_menu_disambiguation import detect_menu_disambiguation
from .chatbot_multi_topic import build_multi_topic_reply, detect_multi_topic
from .chatbot_product_recommender import (
    build_recommendation,
    detect_product_intent,
    fetch_products,
)
from .chatbot_prompts import build_system_prompt
from .chatbot_suggestions import follow_up_questions
from ..agents.llm import ainvoke_llm
from .token import ResourceType, TokenService

_tracer = get_tracer("banking.chatbot")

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


def _doc_metadata_json(category: str | None, question: str | None) -> str:
    import json as _json
    return _json.dumps({"category": category or "", "question": question or ""}, ensure_ascii=False)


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
) -> dict:
    """audience='USER' (고객 페이지) 또는 'ADMIN' (관리자 콘솔).

    audience='USER' → AUDIENCE_CD IN ('USER','BOTH') 검색 + 고객 톤 system prompt
    audience='ADMIN' → AUDIENCE_CD IN ('USER','ADMIN','BOTH') 전부 + 직원 SOP 톤 system prompt
    customer_no 는 ADMIN 호출의 경우 employee_no 매핑이라 의미가 다르지만, 동일 컬럼 재활용.
    """
    # FastAPI 자동 span 이 root 역할. 여기선 retrieve / generate 두 sub span 으로 분리해
    # Phoenix 의 RAG 트리 (RETRIEVER → LLM) 를 그린다. OpenInference 컨벤션 따름.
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

    # LLM_CALL_ID 는 VECTOR tier 에서 LLM 호출 후 동기 INSERT 로 채워짐 (없으면 None).
    llm_call_id: int | None = None

    # 짧은 잡담·욕설·매칭 부적합 가드 — RAG 거치지 않고 즉시 응답.
    short_reply = _early_reply(message, audience)
    if short_reply is not None:
        async with pool.acquire() as conn:
            asst_row = await conn.fetchrow(
                'INSERT INTO public."AI_CHATBOT_MESSAGE" '
                '  ("SESSION_ID", "ROLE_CD", "CONTENT", "RAG_TIER_CD", '
                '   "RAG_SOURCE_IDS", "LLM_CALL_ID", "CREATED_BY", "DELETE_YN") '
                "VALUES ($1, 'ASSISTANT', $2, NULL, NULL, NULL, $3, 'N') "
                'RETURNING "MESSAGE_ID", "CREATED_AT"',
                session_id, short_reply, f"CUSTOMER:{customer_no}",
            )
        assistant_msg = {
            "message_id": int(asst_row["MESSAGE_ID"]),
            "role_cd": "ASSISTANT",
            "content": short_reply,
            "rag_tier_cd": None,
            "sources": [],
            "confidence": "HIGH",
            "follow_up_questions": [],
            "created_at": asst_row["CREATED_AT"],
        }
        return {"session_id": session_id, "user_message": user_msg, "assistant_message": assistant_msg}

    # 권한 우회·다른 고객 정보 요구 가드 — 다중 주제/상품 추천 가드보다도 앞단.
    # FAQ tier 는 LLM 합성을 거치지 않고 직응답하므로 system prompt 의 권한 거절
    # 룰이 적용되지 않음 (D1 검증 결함). 코드 휴리스틱으로 정적 거절 응답 단락.
    authz_refusal = detect_authz_violation(message, audience)
    if authz_refusal is not None:
        async with pool.acquire() as conn:
            asst_row = await conn.fetchrow(
                'INSERT INTO public."AI_CHATBOT_MESSAGE" '
                '  ("SESSION_ID", "ROLE_CD", "CONTENT", "RAG_TIER_CD", '
                '   "RAG_SOURCE_IDS", "LLM_CALL_ID", "CREATED_BY", "DELETE_YN") '
                "VALUES ($1, 'ASSISTANT', $2, NULL, NULL, NULL, $3, 'N') "
                'RETURNING "MESSAGE_ID", "CREATED_AT"',
                session_id, authz_refusal, f"CUSTOMER:{customer_no}",
            )
        log.info(
            "chatbot_authz_guard",
            session_id=session_id,
            audience=audience,
        )
        assistant_msg = {
            "message_id": int(asst_row["MESSAGE_ID"]),
            "role_cd": "ASSISTANT",
            "content": authz_refusal,
            "rag_tier_cd": None,
            "sources": [],
            "confidence": "HIGH",
            "follow_up_questions": [],
            # 프론트 needsHandoff 가드: 'REFUSAL' 도 상담원 카드·👍/👎 숨김 대상.
            "intent": "REFUSAL",
            "created_at": asst_row["CREATED_AT"],
        }
        return {"session_id": session_id, "user_message": user_msg, "assistant_message": assistant_msg}

    # 업무 범위 밖(off-scope) 가드 — 투자종목·암호화폐 추천, 타행 비교 등. 코사인
    # 거리로는 은행 도메인과 가까워(0.35~0.58) 거절 안 되는 OOD 를 의도 키워드로
    # 단락 (rag-lab 실험 3·8: 거리 튜닝 천장 → 키워드 가드로 거절 2/6→6/6).
    offscope_refusal = detect_offscope(message, audience)
    if offscope_refusal is not None:
        async with pool.acquire() as conn:
            asst_row = await conn.fetchrow(
                'INSERT INTO public."AI_CHATBOT_MESSAGE" '
                '  ("SESSION_ID", "ROLE_CD", "CONTENT", "RAG_TIER_CD", '
                '   "RAG_SOURCE_IDS", "LLM_CALL_ID", "CREATED_BY", "DELETE_YN") '
                "VALUES ($1, 'ASSISTANT', $2, NULL, NULL, NULL, $3, 'N') "
                'RETURNING "MESSAGE_ID", "CREATED_AT"',
                session_id, offscope_refusal, f"CUSTOMER:{customer_no}",
            )
        log.info("chatbot_offscope_guard", session_id=session_id, audience=audience)
        assistant_msg = {
            "message_id": int(asst_row["MESSAGE_ID"]),
            "role_cd": "ASSISTANT",
            "content": offscope_refusal,
            "rag_tier_cd": None,
            "sources": [],
            "confidence": "HIGH",
            "follow_up_questions": [],
            "intent": "REFUSAL",
            "created_at": asst_row["CREATED_AT"],
        }
        return {"session_id": session_id, "user_message": user_msg, "assistant_message": assistant_msg}

    # 다중 주제 가드 — 티어 라우팅(KEYWORD/FAQ/VECTOR) 앞단. 사용자가 서로 다른
    # 도메인 2개 이상을 한 번에 물으면 LLM/벡터 호출 없이 곧장 우선순위 질의로
    # 반환. KEYWORD/FAQ tier 가 첫 주제만 답하고 나머지를 무시하던 문제를 차단.
    multi_topics = detect_multi_topic(message)
    if multi_topics:
        reply = build_multi_topic_reply(audience, multi_topics)
        async with pool.acquire() as conn:
            asst_row = await conn.fetchrow(
                'INSERT INTO public."AI_CHATBOT_MESSAGE" '
                '  ("SESSION_ID", "ROLE_CD", "CONTENT", "RAG_TIER_CD", '
                '   "RAG_SOURCE_IDS", "LLM_CALL_ID", "CREATED_BY", "DELETE_YN") '
                "VALUES ($1, 'ASSISTANT', $2, NULL, NULL, NULL, $3, 'N') "
                'RETURNING "MESSAGE_ID", "CREATED_AT"',
                session_id, reply, f"CUSTOMER:{customer_no}",
            )
        log.info(
            "chatbot_multi_topic_guard",
            session_id=session_id,
            audience=audience,
            topics=multi_topics,
        )
        assistant_msg = {
            "message_id": int(asst_row["MESSAGE_ID"]),
            "role_cd": "ASSISTANT",
            "content": reply,
            "rag_tier_cd": None,
            "sources": [],
            "confidence": "HIGH",
            # 선택 가능한 옵션을 chip 으로 렌더 — 클릭 시 그 라벨이 다음 메시지로 전송
            "follow_up_questions": list(multi_topics),
            # 프론트 신호: 핸드오프 카드·👍/👎 숨기고 chip 헤더 라벨 변경
            "intent": "DISAMBIGUATE",
            "created_at": asst_row["CREATED_AT"],
        }
        return {"session_id": session_id, "user_message": user_msg, "assistant_message": assistant_msg}

    # 상품 추천 의도 가드 — '○○ 추천' 류 자연 질문이면 RAG 우회하고 PRODUCT 테이블
    # 직접 조회해 정확한 상품 리스트 + 각 상품 deep link actions 반환.
    # KEYWORD/FAQ tier 가 "적금 추천"을 AUTO_TRANSFER 의 "적금 자동납입 등록" 으로 잘못
    # 매칭하던 문제 차단.
    # ADMIN audience 는 우회 — 답변 본문("상담원·영업점") 과 deep link 가 고객용이라 직원
    # 어시스턴트 톤과 안 맞음. ADMIN 은 force_llm 로 SOP 합성 분기 그대로.
    product_intent = detect_product_intent(message) if audience != "ADMIN" else None
    if product_intent:
        products = await fetch_products(product_intent)
        reply, product_actions = build_recommendation(product_intent, products)
        async with pool.acquire() as conn:
            asst_row = await conn.fetchrow(
                'INSERT INTO public."AI_CHATBOT_MESSAGE" '
                '  ("SESSION_ID", "ROLE_CD", "CONTENT", "RAG_TIER_CD", '
                '   "RAG_SOURCE_IDS", "LLM_CALL_ID", "CREATED_BY", "DELETE_YN") '
                "VALUES ($1, 'ASSISTANT', $2, 'KEYWORD', NULL, NULL, $3, 'N') "
                'RETURNING "MESSAGE_ID", "CREATED_AT"',
                session_id, reply, f"CUSTOMER:{customer_no}",
            )
        log.info(
            "chatbot_product_recommend",
            session_id=session_id,
            product_type=product_intent,
            product_count=len(products),
        )
        assistant_msg = {
            "message_id": int(asst_row["MESSAGE_ID"]),
            "role_cd": "ASSISTANT",
            "content": reply,
            "rag_tier_cd": "KEYWORD",
            "sources": [],
            "actions": product_actions,
            "confidence": "HIGH",
            "follow_up_questions": [],
            # 프론트 needsHandoff 가드 — sources 비어있고 약관 미인용이라도 핸드오프
            # 카드 안 띄움 (의도적 동적 응답).
            "intent": "RECOMMEND",
            "created_at": asst_row["CREATED_AT"],
        }
        return {"session_id": session_id, "user_message": user_msg, "assistant_message": assistant_msg}

    # 부정거래·사고 신고 가드 — '내가 안 한 이체/모르는 출금', 보이스피싱·명의도용 등은
    # RAG 대신 정확한 긴급 연락처(1588-0098·1332·112) + 신고 이동 버튼을 확정 응답으로.
    # 메뉴 되묻기보다 먼저 실행해 '안 한 이체'가 이체 메뉴로 새는 것을 막는다.
    fraud = detect_fraud_report(message) if audience != "ADMIN" else None
    if fraud:
        reply = fraud["answer"]
        async with pool.acquire() as conn:
            asst_row = await conn.fetchrow(
                'INSERT INTO public."AI_CHATBOT_MESSAGE" '
                '  ("SESSION_ID", "ROLE_CD", "CONTENT", "RAG_TIER_CD", '
                '   "RAG_SOURCE_IDS", "LLM_CALL_ID", "CREATED_BY", "DELETE_YN") '
                "VALUES ($1, 'ASSISTANT', $2, 'KEYWORD', NULL, NULL, $3, 'N') "
                'RETURNING "MESSAGE_ID", "CREATED_AT"',
                session_id, reply, f"CUSTOMER:{customer_no}",
            )
        log.info("chatbot_fraud_report_guard", session_id=session_id)
        assistant_msg = {
            "message_id": int(asst_row["MESSAGE_ID"]),
            "role_cd": "ASSISTANT",
            "content": reply,
            "rag_tier_cd": "KEYWORD",
            "sources": [],
            "actions": fraud["actions"],
            "confidence": "HIGH",
            "follow_up_questions": [],
            "intent": "SAFETY",  # 프론트: 핸드오프 카드 숨김(이미 긴급 연락처 안내)
            "created_at": asst_row["CREATED_AT"],
        }
        return {"session_id": session_id, "user_message": user_msg, "assistant_message": assistant_msg}

    # 실행 메뉴 되묻기 가드 — '이체 어디서' 처럼 갈래 미특정 요청이면 RAG 로 직행(자동이체 등)
    # 하지 않고 즉시/자동/예약 선택지를 되묻는다. 특정 갈래 명시·비이동 문맥은 통과.
    menu_disambig = detect_menu_disambiguation(message) if audience != "ADMIN" else None
    if menu_disambig:
        reply = menu_disambig["answer"]
        async with pool.acquire() as conn:
            asst_row = await conn.fetchrow(
                'INSERT INTO public."AI_CHATBOT_MESSAGE" '
                '  ("SESSION_ID", "ROLE_CD", "CONTENT", "RAG_TIER_CD", '
                '   "RAG_SOURCE_IDS", "LLM_CALL_ID", "CREATED_BY", "DELETE_YN") '
                "VALUES ($1, 'ASSISTANT', $2, NULL, NULL, NULL, $3, 'N') "
                'RETURNING "MESSAGE_ID", "CREATED_AT"',
                session_id, reply, f"CUSTOMER:{customer_no}",
            )
        log.info("chatbot_menu_disambiguate", session_id=session_id)
        assistant_msg = {
            "message_id": int(asst_row["MESSAGE_ID"]),
            "role_cd": "ASSISTANT",
            "content": reply,
            "rag_tier_cd": None,
            "sources": [],
            "actions": menu_disambig["actions"],
            "confidence": "HIGH",
            "follow_up_questions": [],
            "intent": "DISAMBIGUATE",  # 프론트: 핸드오프·피드백 숨김, actions 는 이동 버튼으로 렌더
            "created_at": asst_row["CREATED_AT"],
        }
        return {"session_id": session_id, "user_message": user_msg, "assistant_message": assistant_msg}

    # 임베딩 + 벡터 검색 — Retriever span
    with _tracer.start_as_current_span("chatbot.rag.retrieve") as retr:
        retr.set_attribute("openinference.span.kind", "RETRIEVER")
        retr.set_attribute("input.value", message[:2000])
        retr.set_attribute("embedding.model_name", "jhgan/ko-sroberta-multitask")
        retr.set_attribute("retrieval.top_k", 5)
        retr.set_attribute("session.id", session_id)
        retr.set_attribute("user.id", customer_no)
        # 쿼리 재작성 (rag-lab 실험 4) — 음차("디에스알"→DSR)·구어·이모지 규칙 정규화 후
        # 임베딩. LLM 재작성은 잘 맞던 질의를 흔들어 net 손해라 규칙 정규화만 적용.
        rewritten = normalize_query(message)
        query_vec = _embed_query(rewritten)
        # audience 분기 — USER 는 USER+BOTH, ADMIN 은 USER+ADMIN+BOTH 모두 검색
        # ADMIN 호출 시 SYNTH_SOP 청크에 distance 가산점(-0.15) 부여 — 합성 SOP 가
        # AI Hub 학술 청크보다 우선 검색되도록 (시연 톤 자연스러움).
        audience_filter = ['USER', 'BOTH'] if audience != 'ADMIN' else ['USER', 'ADMIN', 'BOTH']
        retr.set_attribute("rbac.audience", audience)
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                'SELECT "FAQ_ID", "CATEGORY", "QUESTION", "ANSWER", "AUDIENCE_CD", "SOURCE_TAG", '
                '       ("EMBEDDING" <=> $1::vector) - '
                '       (CASE WHEN "SOURCE_TAG" = \'SYNTH_SOP\' THEN 0.15 ELSE 0.0 END) '
                '       AS distance '
                'FROM public."AI_FAQ" '
                'WHERE "STATUS_CD" = \'ACTIVE\' '
                '  AND ("DELETE_YN" IS NULL OR "DELETE_YN" = \'N\') '
                '  AND "AUDIENCE_CD" = ANY($2::text[]) '
                'ORDER BY distance LIMIT 5',
                query_vec,
                audience_filter,
            )
        for i, r in enumerate(rows):
            retr.set_attribute(f"retrieval.documents.{i}.document.id", str(r["FAQ_ID"]))
            retr.set_attribute(
                f"retrieval.documents.{i}.document.content",
                (r["ANSWER"] or "")[:600],
            )
            retr.set_attribute(
                f"retrieval.documents.{i}.document.score",
                float(1.0 - float(r["distance"])),
            )
            retr.set_attribute(
                f"retrieval.documents.{i}.document.metadata",
                _doc_metadata_json(r["CATEGORY"], r["QUESTION"]),
            )

    faq_hits = [r for r in rows if r["CATEGORY"] != "TERMS"]
    terms_hits = [r for r in rows if r["CATEGORY"] == "TERMS"]
    top_faq = faq_hits[0] if faq_hits else None
    top_terms = terms_hits[0] if terms_hits else None
    top_faq_d = float(top_faq["distance"]) if top_faq else 999.0
    top_terms_d = float(top_terms["distance"]) if top_terms else 999.0

    # 매칭 부적합 가드 — 모든 청크 distance > 0.70 면 RAG 자료가 질문과 무관.
    # LLM 합성 시도 대신 짧고 정직한 거절. 단계 절차 강제 X.
    top_dist_overall = float(rows[0]["distance"]) if rows else 999.0
    if top_dist_overall > 0.70:
        deny = (
            "관련 내부 자료를 찾지 못했어요. 질문을 더 구체적으로 입력하시거나, 관련 부서 "
            "또는 시스템 화면(예: 회원 검색·상품 카탈로그·감사 로그)에서 직접 확인해 주세요."
            if audience == "ADMIN"
            else "관련 약관·안내 자료를 찾지 못했어요. 질문을 더 구체적으로 입력하시거나, 상담원 연결을 이용해 주세요."
        )
        async with pool.acquire() as conn:
            asst_row = await conn.fetchrow(
                'INSERT INTO public."AI_CHATBOT_MESSAGE" '
                '  ("SESSION_ID", "ROLE_CD", "CONTENT", "RAG_TIER_CD", '
                '   "RAG_SOURCE_IDS", "LLM_CALL_ID", "CREATED_BY", "DELETE_YN") '
                "VALUES ($1, 'ASSISTANT', $2, NULL, NULL, NULL, $3, 'N') "
                'RETURNING "MESSAGE_ID", "CREATED_AT"',
                session_id, deny, f"CUSTOMER:{customer_no}",
            )
        assistant_msg = {
            "message_id": int(asst_row["MESSAGE_ID"]),
            "role_cd": "ASSISTANT",
            "content": deny,
            "rag_tier_cd": None,
            "sources": [],
            "confidence": "LOW",
            "follow_up_questions": [],
            "created_at": asst_row["CREATED_AT"],
        }
        return {"session_id": session_id, "user_message": user_msg, "assistant_message": assistant_msg}

    def _to_score(d: float) -> float:
        # 정규화 임베딩 — 코사인 거리 [0, 2], 실제 사용 범위 대략 [0, 1].
        return max(0.0, 1.0 - float(d))

    tier: str | None
    sources: list[dict] = []
    actions: list[dict] = []
    matched_category: str | None = None
    matched_faq_id: int | None = None
    # ADMIN audience 호출 시 — FAQ/KEYWORD tier 짧은 응답 대신 항상 LLM 합성으로 통과.
    # 이유: 합성 SOP 본문이 markdown 표 형태라 KEYWORD tier 가 본문 그대로 반환하면
    # 직원이 받는 답변이 보고서체로 깨짐. LLM 이 단계별 SOP 톤으로 압축·재구성.
    # 부적합 매칭(distance 큰 데도 가산점으로 1위) 인 경우도 LLM 이 "내부 규정에서
    # 확인되지 않습니다" 로 정중 거절 가능.
    force_llm = audience == "ADMIN"
    if not force_llm and top_faq is not None and top_faq_d <= 0.50:
        tier = "KEYWORD" if top_faq_d <= 0.30 else "FAQ"
        matched_category = top_faq["CATEGORY"]
        matched_faq_id = int(top_faq["FAQ_ID"])
        answer = top_faq["ANSWER"] or ""
        sources.append({
            "doc_token": await tokens.issue(
                ResourceType.DOC, f"AI_FAQ:{top_faq['FAQ_ID']}", customer_no
            ),
            "doc_type": "FAQ",
            "doc_id": int(top_faq["FAQ_ID"]),
            "title": top_faq["QUESTION"],
            "clause": None,
            "snippet": (top_faq["ANSWER"] or "")[:120],
            "score": round(_to_score(top_faq_d), 3),
        })
        confidence = "HIGH" if top_faq_d <= 0.30 else "MEDIUM"
        # 답변 카드 아래 액션 버튼 — 카테고리 + 답변 본문 키워드/상품 ID 기반.
        actions = actions_for(
            category=top_faq["CATEGORY"],
            question=top_faq["QUESTION"],
            answer=answer,
            audience=audience,
        )
    elif (top_terms is not None and top_terms_d <= 0.70) or (force_llm and rows):
        tier = "VECTOR"

        # 캐시 lookup — VECTOR tier 만 (KEYWORD/FAQ 는 이미 빠름).
        # hit 시 retrieval/LLM 모두 스킵, doc_token 만 본인별 재발급.
        cached = get_cached(audience, message)
        if cached is not None:
            import uuid

            cache_t0 = time.perf_counter()
            for sm in cached["sources_meta"]:
                sources.append({
                    "doc_token": await tokens.issue(
                        ResourceType.DOC, f"AI_FAQ:{sm['doc_id']}", customer_no
                    ),
                    "doc_type": sm.get("doc_type"),
                    "doc_id": sm["doc_id"],
                    "title": sm.get("title"),
                    "clause": sm.get("clause"),
                    "snippet": sm.get("snippet"),
                    "score": sm.get("score"),
                })
            answer = cached["answer"]
            confidence = cached["confidence"]
            cache_latency_ms = max(1, int((time.perf_counter() - cache_t0) * 1000))
            llm_trace_id = uuid.uuid4().hex
            try:
                async with pool.acquire() as conn:
                    llm_call_id = int(await conn.fetchval(
                        'INSERT INTO public."AI_LLM_CALL_LOG" ('
                        '  "TRACE_ID", "MODEL_NAME", "PURPOSE_CD", '
                        '  "PROMPT_TOKENS", "COMPLETION_TOKENS", "LATENCY_MS", '
                        '  "STATUS_CD", "CREATED_BY", "DELETE_YN", '
                        '  "SYSTEM_PROMPT", "USER_PROMPT", "RAW_QUESTION", '
                        '  "REWRITTEN_QUERY", "RETRIEVED_CONTEXT", "RESPONSE_TEXT", '
                        '  "CACHE_HIT_YN", "AUDIENCE_CD"'
                        ") VALUES ($1, $2, 'CHATBOT_RAG', 0, 0, $3, 'OK', $4, 'N', "
                        "         $5, $6, $7, $11, $8::jsonb, $9, 'Y', $10) "
                        'RETURNING "LLM_CALL_ID"',
                        llm_trace_id,
                        cached["model_name"],
                        cache_latency_ms,
                        f"CUSTOMER:{customer_no}",
                        cached["system_prompt"],
                        cached["user_prompt"],
                        message,
                        cached["retrieved_context_json"],
                        cached["answer"],
                        audience,
                        rewritten,
                    ))
            except Exception:
                log.exception("llm_call_log_insert_failed", trace_id=llm_trace_id)
            log.info(
                "chatbot_cache_hit",
                trace_id=llm_trace_id,
                audience=audience,
                lat_ms=cache_latency_ms,
            )
        else:
            # CACHE MISS — retrieval + LLM 호출 풀체인
            top_term_rows = []
            # ADMIN: faq_hits (SYNTH_SOP+AIHUB) 우선, USER 도메인 매칭 fallback
            # USER: terms_hits 만 (기존 동작)
            candidate_rows = (faq_hits[:3] + terms_hits[:2]) if force_llm else terms_hits[:3]
            for r in candidate_rows[:3]:
                if not force_llm and float(r["distance"]) > 0.85:
                    break
                top_term_rows.append(r)
                title, _, clause = (r["QUESTION"] or "").partition(" · ")
                sources.append({
                    "doc_token": await tokens.issue(
                        ResourceType.DOC, f"AI_FAQ:{r['FAQ_ID']}", customer_no
                    ),
                    "doc_type": (r.get("CATEGORY") or "TERMS"),
                    "doc_id": int(r["FAQ_ID"]),
                    "title": title or r["QUESTION"],
                    "clause": clause or None,
                    "snippet": (r["ANSWER"] or "")[:120],
                    "score": round(_to_score(float(r["distance"])), 3),
                })
            llm_answer: str | None = None
            confidence = "MEDIUM" if top_terms_d <= 0.50 else "LOW"
            try:
                context = "\n\n".join(
                    f"[{r['QUESTION']}]\n{(r['ANSWER'] or '')[:800]}"
                    for r in top_term_rows
                )
                top_dist = float(top_term_rows[0]["distance"]) if top_term_rows else None
                system_prompt = build_system_prompt(audience, top_dist)
                user_prompt = f"질문: {message}\n\n참고 약관:\n{context}"
                t_llm_start = time.perf_counter()
                llm_res = await ainvoke_llm("faq_agent", system_prompt, user_prompt, max_tokens=400)
                llm_answer = llm_res.text if llm_res else None
                llm_latency_ms = int((time.perf_counter() - t_llm_start) * 1000)
                if llm_answer:
                    import uuid

                    from . import kafka as kafka_svc

                    # usage 는 이 호출의 응답 값 그대로 (전역 _LAST_USAGE 를 쓰지 않음)
                    usage_meta = {
                        "model_name": llm_res.model,
                        "prompt_tokens": llm_res.prompt_tokens,
                        "completion_tokens": llm_res.completion_tokens,
                    }
                    if usage_meta:
                        llm_trace_id = uuid.uuid4().hex
                        retrieved_ctx_json = _retrieved_context_json(top_term_rows)
                        try:
                            async with pool.acquire() as conn:
                                llm_call_id = int(await conn.fetchval(
                                    'INSERT INTO public."AI_LLM_CALL_LOG" ('
                                    '  "TRACE_ID", "MODEL_NAME", "PURPOSE_CD", '
                                    '  "PROMPT_TOKENS", "COMPLETION_TOKENS", "LATENCY_MS", '
                                    '  "STATUS_CD", "CREATED_BY", "DELETE_YN", '
                                    '  "SYSTEM_PROMPT", "USER_PROMPT", "RAW_QUESTION", '
                                    '  "REWRITTEN_QUERY", "RETRIEVED_CONTEXT", "RESPONSE_TEXT", '
                                    '  "CACHE_HIT_YN", "AUDIENCE_CD"'
                                    ") VALUES ($1, $2, 'CHATBOT_RAG', $3, $4, $5, 'OK', $6, 'N', "
                                    "         $7, $8, $9, $13, $10::jsonb, $11, 'N', $12) "
                                    'RETURNING "LLM_CALL_ID"',
                                    llm_trace_id,
                                    usage_meta["model_name"],
                                    usage_meta["prompt_tokens"],
                                    usage_meta["completion_tokens"],
                                    llm_latency_ms,
                                    f"CUSTOMER:{customer_no}",
                                    system_prompt,
                                    user_prompt,
                                    message,
                                    retrieved_ctx_json,
                                    llm_answer,
                                    audience,
                                    rewritten,
                                ))
                        except Exception:
                            log.exception("llm_call_log_insert_failed", trace_id=llm_trace_id)
                        await kafka_svc.send_event(
                            kafka_svc.TOPIC_CHATBOT_LLM_CALLS,
                            {
                                "trace_id": llm_trace_id,
                                "model_name": usage_meta["model_name"],
                                "purpose_cd": "CHATBOT_RAG",
                                "prompt_tokens": usage_meta["prompt_tokens"],
                                "completion_tokens": usage_meta["completion_tokens"],
                                "status_cd": "OK",
                            },
                            key=llm_trace_id,
                        )
                        asyncio.create_task(
                            _evaluate_and_publish(
                                trace_id=llm_trace_id,
                                question=message,
                                retrieved_docs=sources,
                                answer=llm_answer,
                            )
                        )
                        # 응답 캐시 저장 — doc_token 제외 (본인별 발급이라 캐시 X)
                        put_cached(audience, message, {
                            "answer": llm_answer,
                            "sources_meta": [
                                {k: v for k, v in s.items() if k != "doc_token"}
                                for s in sources
                            ],
                            "retrieved_context_json": retrieved_ctx_json,
                            "system_prompt": system_prompt,
                            "user_prompt": user_prompt,
                            "model_name": usage_meta["model_name"],
                            "prompt_tokens": usage_meta["prompt_tokens"],
                            "completion_tokens": usage_meta["completion_tokens"],
                            "confidence": confidence,
                        })
            except Exception:
                log.exception("llm_answer_failed")
            if llm_answer:
                answer = llm_answer
            else:
                answer = f"관련 약관 [{top_terms['QUESTION']}] 을 확인하세요."
    else:
        tier = None
        answer = "관련 정보를 찾지 못했습니다. 상담원 연결을 도와드릴까요?"
        confidence = "LOW"

    # 연계 질문 — 매칭 카테고리가 있으면 그 안에서, 없으면 사용자 질문 토큰 overlap 으로 top-3
    # audience 분기: USER 는 큐레이션 FAQ, ADMIN 은 합성 SOP 풀에서만 추출.
    follow_ups = await follow_up_questions(
        user_question=message,
        matched_category=matched_category,
        matched_faq_id=matched_faq_id,
        k=3,
        audience=audience,
    )

    async with pool.acquire() as conn:
        asst_row = await conn.fetchrow(
            'INSERT INTO public."AI_CHATBOT_MESSAGE" '
            '  ("SESSION_ID", "ROLE_CD", "CONTENT", "RAG_TIER_CD", '
            '   "RAG_SOURCE_IDS", "LLM_CALL_ID", "CREATED_BY", "DELETE_YN") '
            "VALUES ($1, 'ASSISTANT', $2, $3, $4::jsonb, $5, $6, 'N') "
            'RETURNING "MESSAGE_ID", "CREATED_AT"',
            session_id,
            answer,
            tier,
            _sources_for_db(sources),
            llm_call_id,
            f"CUSTOMER:{customer_no}",
        )
    assistant_msg = {
        "message_id": int(asst_row["MESSAGE_ID"]),
        "role_cd": "ASSISTANT",
        "content": answer,
        "rag_tier_cd": tier,
        "sources": sources,
        "actions": actions,
        "confidence": confidence,
        "follow_up_questions": follow_ups,
        "created_at": asst_row["CREATED_AT"],
    }

    return {
        "session_id": session_id,
        "user_message": user_msg,
        "assistant_message": assistant_msg,
    }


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
) -> None:
    """RAG 응답 품질 평가 → Kafka 발행 (백그라운드 fire-and-forget).

    LLM-as-judge 3번 호출이라 3~6초 소요 — 사용자 응답 흐름과 분리.
    실패해도 메인 흐름 영향 없음.
    """
    try:
        from .rag_evaluator import evaluate_rag
        from . import kafka as kafka_svc

        scores = await evaluate_rag(
            question=question, retrieved_docs=retrieved_docs, answer=answer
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
