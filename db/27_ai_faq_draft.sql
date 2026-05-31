-- ===================================================================
-- 27_ai_faq_draft.sql — FAQ 초안 큐 (KNOWLEDGE_GAP 피드백 → 사람 승인 → AI_FAQ 반영)
-- ===================================================================
-- 챗봇 피드백 루프의 뒤 절반.
-- 흐름:
--   AI_CHATBOT_FEEDBACK (👎 + ISSUE_CATEGORY=KNOWLEDGE_GAP)
--     → 직전 USER 질문 묶음 + LLM 초안 작성
--     → AI_FAQ_DRAFT (STATUS_CD=PENDING)
--     → 관리자 승인 → AI_FAQ INSERT (STATUS=ACTIVE, SOURCE_TAG=GAP_DRAFT)
--     → 증분 임베딩 스크립트(backend/app/scripts/embed_missing.py) 재실행으로 벡터 색인
--       (build_embeddings.py 는 TRUNCATE 라 사용 금지 — 승인본 삭제됨)
--
-- 자동 임베딩은 의도적으로 안 함: (1) 잘못된 자동 반영의 규제·신뢰 리스크,
-- (2) 임베딩 모델 호출 비용/시간이 트랜잭션에 부적합. 사람 승인 + 배치 색인이 안전.
--
-- 멱등: CREATE TABLE IF NOT EXISTS.
-- 적용:
--   docker exec -i bank-portfolio-postgres psql -U bank -d bank < db/27_ai_faq_draft.sql
-- ===================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS public."AI_FAQ_DRAFT" (
    "DRAFT_ID"             bigint GENERATED ALWAYS AS IDENTITY,
    "CATEGORY"             varchar(50),
    "QUESTION"             text NOT NULL,
    "ANSWER"               text NOT NULL,
    "AUDIENCE_CD"          varchar(8)  DEFAULT 'USER',
    "SOURCE_TAG"           varchar(20) DEFAULT 'GAP_DRAFT',
    "STATUS_CD"            varchar(10) DEFAULT 'PENDING',
    "SOURCE_FEEDBACK_IDS"  jsonb,
    "SOURCE_QUESTIONS"     jsonb,
    "GENERATED_BY"         varchar(80),
    "REVIEW_NOTE"          text,
    "REVIEWED_BY"          varchar(20),
    "REVIEWED_AT"          timestamp without time zone,
    "APPROVED_FAQ_ID"      bigint,
    "DELETE_YN"            char(1) DEFAULT 'N',
    "CREATED_BY"           varchar(20),
    "CREATED_AT"           timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    "UPDATED_BY"           varchar(20),
    "UPDATED_AT"           timestamp without time zone,
    CONSTRAINT "pk_AI_FAQ_DRAFT" PRIMARY KEY ("DRAFT_ID"),
    CONSTRAINT fk_ai_faq_draft_approved_faq
        FOREIGN KEY ("APPROVED_FAQ_ID") REFERENCES public."AI_FAQ"("FAQ_ID")
);

CREATE INDEX IF NOT EXISTS idx_ai_faq_draft_status
    ON public."AI_FAQ_DRAFT" ("STATUS_CD", "CREATED_AT" DESC);

COMMENT ON TABLE  public."AI_FAQ_DRAFT"
    IS 'FAQ초안큐 | 도메인:AI/RAG | KNOWLEDGE_GAP 피드백 → LLM 초안 → 관리자 승인 → AI_FAQ 반영';
COMMENT ON COLUMN public."AI_FAQ_DRAFT"."STATUS_CD"
    IS '상태 | PENDING(대기) / APPROVED(승인후 AI_FAQ 반영) / REJECTED(반려)';
COMMENT ON COLUMN public."AI_FAQ_DRAFT"."SOURCE_FEEDBACK_IDS"
    IS '근거 피드백 ID 묶음 | jsonb [bigint, ...]';
COMMENT ON COLUMN public."AI_FAQ_DRAFT"."SOURCE_QUESTIONS"
    IS '근거 질문 텍스트 묶음 | jsonb [string, ...]';
COMMENT ON COLUMN public."AI_FAQ_DRAFT"."APPROVED_FAQ_ID"
    IS '승인 시 INSERT 된 AI_FAQ.FAQ_ID FK';

COMMIT;

DO $$
BEGIN
    RAISE NOTICE '27_ai_faq_draft.sql 적용 완료 — AI_FAQ_DRAFT 테이블 + 상태 인덱스';
END $$;
