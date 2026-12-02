-- ===================================================================
-- 32_ai_call_log.sql — 「AI 호출 기록」: LLM 시도 1건 = AI_LLM_CALL_LOG 1행 (공통 작업 8)
-- ===================================================================
-- 지금까지 AI_LLM_CALL_LOG 는 챗봇 VECTOR 경로의 성공 호출만 남았다. 이제 모든 작업(챗봇·업무 도우미·
-- 이상거래 설명·답변 평가·FAQ 초안·라우터 재분류·모델 시험 호출)의 시도를 실패·2순위 대체까지 한 줄씩 남긴다.
--
-- 원문 저장 원칙(2026-12-02 사용자 결정):
--   - 데모 계정 · 관리자 본인 · 자동 작업(시스템) 내용 → 개인정보를 가린 원문을 30일 (RAW_TEXT_YN='Y')
--   - 회원(실제 고객) 내용이 들어간 호출 → 숫자·구조만 (RAW_TEXT_YN='N', 원문 칸 NULL, TEXT_SHAPE 에 칸 이름·크기)
--   - 시스템 프롬프트(우리가 쓴 지시문)는 해시 버전으로 AI_PROMPT_TEXT 에 한 번만
--   - 30일 지난 원문은 원문 칸만 NULL + TEXT_PURGED_AT (다른 표가 LLM_CALL_ID 를 FK 로 가리켜 행은 남김)
--
-- 백엔드는 시작할 때 이 컬럼·표가 있는지 확인하고, 없으면 예전처럼 챗봇 성공 호출만 남긴다
-- (그때도 회원 원문은 남기지 않는다).
-- 멱등: 문장마다 IF NOT EXISTS. 문장마다 짧은 트랜잭션 + SET LOCAL lock_timeout = '5s'.
-- 이미 데이터가 있는 DB 는 직접 적용:
--   docker exec -i bank-portfolio-postgres psql -U bank -d bank -v ON_ERROR_STOP=0 < db/32_ai_call_log.sql
-- ===================================================================

BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE public."AI_LLM_CALL_LOG"
    ADD COLUMN IF NOT EXISTS "AGENT_ID"           character varying(40),
    ADD COLUMN IF NOT EXISTS "OWNER_TYPE"         character varying(10),
    ADD COLUMN IF NOT EXISTS "PROVIDER"           character varying(20),
    ADD COLUMN IF NOT EXISTS "MODEL_RANK"         smallint,
    ADD COLUMN IF NOT EXISTS "SETTINGS"           jsonb,
    ADD COLUMN IF NOT EXISTS "SYSTEM_HASH"        character varying(16),
    ADD COLUMN IF NOT EXISTS "RAW_TEXT_YN"        character(1),
    ADD COLUMN IF NOT EXISTS "TEXT_SHAPE"         jsonb,
    ADD COLUMN IF NOT EXISTS "OUTPUT_JSON"        jsonb,
    ADD COLUMN IF NOT EXISTS "TOOL_CALLS"         jsonb,
    ADD COLUMN IF NOT EXISTS "ERROR_KIND"         character varying(20),
    ADD COLUMN IF NOT EXISTS "COST_USD"           numeric(14, 8),
    ADD COLUMN IF NOT EXISTS "CACHE_READ_TOKENS"  integer,
    ADD COLUMN IF NOT EXISTS "CACHE_WRITE_TOKENS" integer,
    ADD COLUMN IF NOT EXISTS "TRUNCATED_YN"       character(1),
    ADD COLUMN IF NOT EXISTS "TEXT_PURGED_AT"     timestamp without time zone;
COMMIT;

BEGIN;
SET LOCAL lock_timeout = '5s';
-- 칸 설명은 아래 COMMENT 로만 단다(줄끝 한글 주석은 UTF-8 이 아닌 셸로 넣으면 다음 줄까지 먹어 칸이 빠질 수 있음).
CREATE TABLE IF NOT EXISTS public."AI_PROMPT_TEXT" (
    "HASH"       character varying(16) PRIMARY KEY,
    "AGENT_ID"   character varying(40),
    "TEXT"       text NOT NULL,
    "FIRST_SEEN" timestamp without time zone NOT NULL DEFAULT now(),
    "LAST_SEEN"  timestamp without time zone NOT NULL DEFAULT now()
);
COMMIT;

BEGIN;
SET LOCAL lock_timeout = '5s';
-- 예전에 칸이 빠진 채 만들어진 표도 다시 적용하면 채워지게
ALTER TABLE public."AI_PROMPT_TEXT" ADD COLUMN IF NOT EXISTS "AGENT_ID" character varying(40);
COMMIT;

BEGIN;
SET LOCAL lock_timeout = '5s';
CREATE INDEX IF NOT EXISTS idx_ai_llm_call_log_called ON public."AI_LLM_CALL_LOG" ("CALLED_AT" DESC);
COMMIT;

BEGIN;
SET LOCAL lock_timeout = '5s';
CREATE INDEX IF NOT EXISTS idx_ai_llm_call_log_agent ON public."AI_LLM_CALL_LOG" ("AGENT_ID", "CALLED_AT" DESC);
COMMIT;

COMMENT ON COLUMN public."AI_PROMPT_TEXT"."HASH" IS '시스템 프롬프트 sha256 앞 12자';
COMMENT ON TABLE public."AI_PROMPT_TEXT" IS '시스템 프롬프트 버전(해시) — 우리가 쓴 지시문, 회원 내용 없음';
COMMENT ON COLUMN public."AI_LLM_CALL_LOG"."OWNER_TYPE" IS '프롬프트 내용의 주인: admin | member | demo | system';
COMMENT ON COLUMN public."AI_LLM_CALL_LOG"."RAW_TEXT_YN" IS 'Y=가린 원문 저장(데모·관리자·시스템) / N=숫자·구조만(회원)';
COMMENT ON COLUMN public."AI_LLM_CALL_LOG"."MODEL_RANK" IS '대체 순서에서 몇 번째 모델인지 (1=1순위, 2 이상=대체)';
COMMENT ON COLUMN public."AI_LLM_CALL_LOG"."ERROR_KIND" IS 'no_credit | rate_limited | quota | timeout | no_model | bad_key | empty | error';
COMMENT ON COLUMN public."AI_LLM_CALL_LOG"."TEXT_SHAPE" IS '보낸·받은 칸 이름과 크기(글자 수), 출력 JSON 키 — 원문 없이도 구조를 보기 위해';
COMMENT ON COLUMN public."AI_LLM_CALL_LOG"."TEXT_PURGED_AT" IS '보관 기간(기본 30일)이 지나 원문 칸을 비운 시각';

-- 확인
SELECT count(*) AS new_columns FROM information_schema.columns
 WHERE table_name = 'AI_LLM_CALL_LOG'
   AND column_name IN ('AGENT_ID','OWNER_TYPE','PROVIDER','MODEL_RANK','SETTINGS','SYSTEM_HASH','RAW_TEXT_YN',
                       'TEXT_SHAPE','OUTPUT_JSON','TOOL_CALLS','ERROR_KIND','COST_USD','CACHE_READ_TOKENS',
                       'CACHE_WRITE_TOKENS','TRUNCATED_YN','TEXT_PURGED_AT');
SELECT table_name FROM information_schema.tables WHERE table_name = 'AI_PROMPT_TEXT';
