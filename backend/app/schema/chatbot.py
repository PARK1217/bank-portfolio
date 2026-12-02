"""챗봇 3-tier RAG 스키마 — SCR-CB-001 ~ 007 (Signature 중심)."""

from __future__ import annotations

from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field


# ----------------------------------------------------------------------
# SCR-CB-001 메인 / 대화창
# ----------------------------------------------------------------------

class ChatSourceRef(BaseModel):
    doc_token: str = Field(..., description="약관/FAQ docToken")
    doc_type: str = Field(..., description="TERMS / FAQ")
    title: str
    clause: str | None = None
    snippet: str
    score: float | None = None


class ChatAction(BaseModel):
    """답변 카드 아래에 렌더할 액션 버튼 (다음 화면 이동·기능 호출)."""
    label: str = Field(..., description="버튼 텍스트")
    href: str = Field(..., description="이동할 SPA 라우트 (예: /products/201)")
    kind: str = Field("primary", description="primary 강조 / secondary 보조")


class ChatModelRef(BaseModel):
    """답변 모델 — 사용자가 고르거나(요청) 실제로 쓴(응답) 모델."""
    provider: str = Field(..., description="openai / anthropic")
    model: str = Field(..., max_length=100)
    label: str | None = Field(None, description="화면 표시 이름(고객: '빠른 답 · gpt-6-luna', 관리자: 'OpenAI gpt-6-luna')")


class ChatMessageItem(BaseModel):
    model_config = ConfigDict(protected_namespaces=())  # model_used 필드

    message_id: int
    role_cd: str = Field(..., description="USER / ASSISTANT")
    content: str
    rag_tier_cd: str | None = Field(
        None, description="KEYWORD / FAQ / VECTOR (ASSISTANT 메시지에만)"
    )
    sources: list[ChatSourceRef] = Field(default_factory=list)
    actions: list[ChatAction] = Field(
        default_factory=list,
        description="답변 카드 아래 노출할 액션 버튼 (다음 화면 이동·기능 바로가기). KEYWORD/FAQ tier 매칭 시 카테고리·키워드 기반 자동 생성.",
    )
    confidence: str | None = Field(None, description="HIGH/MEDIUM/LOW")
    follow_up_questions: list[str] = Field(
        default_factory=list,
        description="ASSISTANT 메시지 아래 표시할 연계 질문 후보 (k=3)",
    )
    intent: str | None = Field(
        None,
        description="ASSISTANT 응답 의도. None=일반 답변, 'DISAMBIGUATE'=다중 주제 우선순위 질의 (핸드오프·피드백 숨김, follow_up_questions 가 선택 옵션)",
    )
    created_at: datetime
    route: str | None = Field(
        None, description="이 답을 만든 경로(pre_guard / clarify / faq_agent / product_agent / incident_agent). 새 응답에만"
    )
    run_id: str | None = Field(None, description="실행 기록 AI_AGENT_RUN.RUN_ID (기록이 꺼져 있으면 None)")
    model_used: ChatModelRef | None = Field(None, description="이 답을 쓴 LLM (LLM 을 안 쓴 답이면 None)")
    retry_models: list[ChatModelRef] = Field(
        default_factory=list, description="AI 답이 안 나왔을 때 「다른 모델로 다시 물어보기」 버튼 (관리자가 허용한 모델만)"
    )
    budget_reached: bool = Field(False, description="오늘 데모 AI 사용 한도에 닿아 LLM 없이 안내한 답")


class ChatSendRequest(BaseModel):
    session_id: int | None = Field(None, description="None = 신규 세션 시작")
    message: str = Field(..., min_length=1, max_length=2000)
    model: ChatModelRef | None = Field(None, description="답변 모델. None = 자동(관리자 1순위). 허용 목록에 없으면 403")


class ChatSendResponse(BaseModel):
    session_id: int
    user_message: ChatMessageItem
    assistant_message: ChatMessageItem


# ----------------------------------------------------------------------
# SCR-CB-002 카테고리별 FAQ
# ----------------------------------------------------------------------

class FaqItem(BaseModel):
    faq_id: int
    category: str
    question: str
    answer_snippet: str
    hit_count: int


class FaqListResponse(BaseModel):
    category: str | None = None
    items: list[FaqItem]


# ----------------------------------------------------------------------
# SCR-CB-003 약관 검색 (벡터)
# ----------------------------------------------------------------------

class TermsSearchItem(BaseModel):
    doc_token: str
    terms_id: int
    title: str
    clause: str | None = None
    snippet: str
    score: float


class TermsSearchResponse(BaseModel):
    query: str
    items: list[TermsSearchItem]


# ----------------------------------------------------------------------
# SCR-CB-004 대화 이력
# ----------------------------------------------------------------------

class ChatSessionItem(BaseModel):
    session_id: int
    started_at: datetime
    ended_at: datetime | None = None
    status_cd: str
    last_message_snippet: str | None = None


class ChatHistoryResponse(BaseModel):
    sessions: list[ChatSessionItem]


# ----------------------------------------------------------------------
# SCR-CB-005 답변 출처 (약관 원문)
# ----------------------------------------------------------------------

class ChatSourceClause(BaseModel):
    clause: str
    body: str


class ChatSourceResponse(BaseModel):
    doc_token: str
    terms_id: int
    title: str
    version: int
    effective_date: str
    clauses: list[ChatSourceClause]


# ----------------------------------------------------------------------
# SCR-CB-006 상담원 연결 (Later)
# ----------------------------------------------------------------------

class ChatHandoffRequest(BaseModel):
    session_id: int
    category: str
    content: str
    attach_recent_n: int = Field(20, ge=1, le=200, description="첨부할 최근 메시지 개수")


class ChatHandoffResponse(BaseModel):
    complaint_token: str


# ----------------------------------------------------------------------
# SCR-CB-007 피드백 (Signature — Phoenix 평가 연계)
# ----------------------------------------------------------------------

class ChatFeedbackRequest(BaseModel):
    message_id: int
    rating: int = Field(..., description="1=👎 / 5=👍")
    comment: str | None = Field(None, max_length=1000)
    issue_category: str | None = Field(
        None,
        max_length=40,
        description="👎 카테고리 — RETRIEVAL_MISS / ANSWER_INCORRECT / KNOWLEDGE_GAP / LENGTH / OTHER",
    )


# ----------------------------------------------------------------------
# 추천 질문 (EmptyState 개인화)
# ----------------------------------------------------------------------

class ChatSuggestionItem(BaseModel):
    faq_id: int
    category: str
    question: str


class ChatSuggestionsResponse(BaseModel):
    items: list[ChatSuggestionItem]


class ChatModelsResponse(BaseModel):
    """「답변 모델: 자동 ▾」 칩 목록 + 오늘 데모 한도 상태."""
    models: list[ChatModelRef]
    budget_reached: bool = False
