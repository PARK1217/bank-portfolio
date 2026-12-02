-- ===================================================================
-- 31_ai_settings.sql — AI 모델 설정 · 환율 · 달러 비용 / 사용자 구분 칸
-- ===================================================================
-- AI 키를 OpenAI·Anthropic 두 개로 맞추고 관리자가 모델을 고르게 하면서 필요한 것:
--   AI_APP_SETTING : 관리자 설정(작업 종류별 1·2순위 llm_model_chains, 사용자에게 보여 줄 모델 llm_user_models)
--   AI_FX_RATE     : 한국은행 ECOS 원/달러 매매기준율을 하루 한 번 저장(기준일·환율·출처)
--   AI_AGENT_STEP.COST_USD, AI_AGENT_RUN.TOTAL_COST_USD : 비용을 달러로 저장(원화는 화면에서 환율로 계산)
--   AI_AGENT_RUN.USER_TYPE       : admin | member | demo | system (비용 합계를 사용자 구분별로)
--   AI_AGENT_RUN.REQUESTED_MODEL : 사용자가 고른 모델 "제공사:모델" (자동이면 NULL)
--
-- 백엔드는 시작할 때 이 테이블·컬럼이 있는지 확인하고, 없으면 그 기능만 끈다(기본 모델 순서·원화 NULL 로 그대로 동작).
-- 멱등: 문장마다 IF NOT EXISTS. 문장마다 짧은 트랜잭션 + SET LOCAL lock_timeout = '5s'.
-- 이미 데이터가 있는 DB 는 initdb 마운트가 실행되지 않으므로 직접 적용:
--   docker exec -i bank-portfolio-postgres psql -U bank -d bank -v ON_ERROR_STOP=0 < db/31_ai_settings.sql
--   확인: ... -c '\d "AI_APP_SETTING"'  /  ... -c '\d "AI_AGENT_RUN"' (TOTAL_COST_USD·USER_TYPE·REQUESTED_MODEL)
-- ===================================================================

BEGIN;
SET LOCAL lock_timeout = '5s';
CREATE TABLE IF NOT EXISTS public."AI_APP_SETTING" (
    "KEY"        character varying(60) PRIMARY KEY,
    "VALUE"      jsonb NOT NULL,
    "UPDATED_AT" timestamp without time zone NOT NULL DEFAULT now(),
    "UPDATED_BY" character varying(40)              -- 저장한 직원 사번
);
COMMIT;

BEGIN;
SET LOCAL lock_timeout = '5s';
CREATE TABLE IF NOT EXISTS public."AI_FX_RATE" (
    "RATE_DATE"  character(8) PRIMARY KEY,           -- 환율 기준일 YYYYMMDD (ECOS TIME)
    "USD_KRW"    numeric(10, 2) NOT NULL,           -- 원/미국달러 매매기준율
    "SOURCE"     character varying(40) NOT NULL,   -- ECOS 731Y001/0000001
    "FETCHED_AT" timestamp without time zone NOT NULL DEFAULT now()
);
COMMIT;

BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE public."AI_AGENT_STEP" ADD COLUMN IF NOT EXISTS "COST_USD" numeric(14, 8);
COMMIT;

BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE public."AI_AGENT_RUN" ADD COLUMN IF NOT EXISTS "TOTAL_COST_USD" numeric(14, 8);
COMMIT;

BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE public."AI_AGENT_RUN" ADD COLUMN IF NOT EXISTS "USER_TYPE" character varying(10);
COMMIT;

BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE public."AI_AGENT_RUN" ADD COLUMN IF NOT EXISTS "REQUESTED_MODEL" character varying(120);
COMMIT;

BEGIN;
SET LOCAL lock_timeout = '5s';
CREATE INDEX IF NOT EXISTS idx_ai_agent_step_llm_day ON public."AI_AGENT_STEP" ("KIND", "STARTED_AT");
COMMIT;

COMMENT ON TABLE public."AI_APP_SETTING" IS 'AI 관리자 설정 (llm_model_chains · llm_user_models)';
COMMENT ON TABLE public."AI_FX_RATE" IS '한국은행 ECOS 원/달러 매매기준율 (하루 1번 저장)';
COMMENT ON COLUMN public."AI_AGENT_STEP"."COST_USD" IS 'LLM 비용(달러) = 토큰 × config/llm_prices.yaml 단가. 단가 없으면 NULL';
COMMENT ON COLUMN public."AI_AGENT_RUN"."USER_TYPE" IS 'admin | member | demo | system';

-- 확인
SELECT table_name FROM information_schema.tables WHERE table_name IN ('AI_APP_SETTING', 'AI_FX_RATE');
SELECT table_name, column_name FROM information_schema.columns
 WHERE (table_name = 'AI_AGENT_STEP' AND column_name = 'COST_USD')
    OR (table_name = 'AI_AGENT_RUN' AND column_name IN ('TOTAL_COST_USD', 'USER_TYPE', 'REQUESTED_MODEL'));
