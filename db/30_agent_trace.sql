-- ===================================================================
-- 30_agent_trace.sql — 에이전트 실행 기록 (AI_AGENT_RUN / AI_AGENT_STEP)
--                      + 기존 AI_LLM_CALL_LOG 에 RUN_ID · STEP_ID 연결 컬럼
-- ===================================================================
-- 챗봇을 "안내 에이전트 → 기능 에이전트 → 도구" 구조(LangGraph)로 바꾸면서,
-- 요청 1건이 어떤 에이전트·도구·모델을 어떤 순서로 거쳤는지와 토큰·비용을 남긴다.
--
--   AI_AGENT_RUN  : 요청 1건 (채팅 / 이상거래 설명 / FAQ 초안 / 답변 평가)
--   AI_AGENT_STEP : 그 요청의 단계 (guard · router · agent · tool · llm · finalize)
--   AI_LLM_CALL_LOG.RUN_ID / STEP_ID : 기존 LLM 호출 로그를 실행 기록에 잇는다(기존 행·API 는 그대로, NULL 허용)
--
-- 백엔드는 시작할 때 이 테이블·컬럼이 있는지 확인하고, 없으면 실행 기록만 끈다(동작은 그대로).
-- 멱등: 문장마다 IF NOT EXISTS. 한 트랜잭션으로 묶지 않는다 — 앞 문장이 실패해도 뒤 문장이 조용히
-- 건너뛰어지지 않게(실패하면 그 문장의 오류가 그대로 보임).
-- 적용: docker exec -i <postgres> psql -U bank -d bank < db/30_agent_trace.sql
-- ===================================================================

CREATE TABLE IF NOT EXISTS public."AI_AGENT_RUN" (
    "RUN_ID"              uuid PRIMARY KEY,
    "PARENT_RUN_ID"       uuid,                          -- 답변 평가 run → 채팅 run
    "STARTED_AT"          timestamp without time zone NOT NULL DEFAULT now(),
    "FINISHED_AT"         timestamp without time zone,
    "ENTRY"               character varying(20) NOT NULL, -- chat | fds | admin | eval
    "USER_REF"            character varying(40),         -- 가린 값 (예: CUSTOMER:****99)
    "AUDIENCE_CD"         character varying(10),         -- USER / ADMIN
    "SESSION_ID"          bigint,                        -- AI_CHATBOT_SESSION
    "REQUEST_SUMMARY"     text,                          -- 개인정보를 가린 200자 요약
    "ROUTE"               character varying(40),         -- 라우터가 고른 경로 (faq_agent 등)
    "STATUS"              character varying(20) NOT NULL DEFAULT 'running', -- running | ok | handoff | refused | error
    "OUTCOME"             character varying(40),         -- 결과 코드 (faq_keyword, no_match, vector_llm_failed …)
    "TOTAL_INPUT_TOKENS"  integer NOT NULL DEFAULT 0,
    "TOTAL_OUTPUT_TOKENS" integer NOT NULL DEFAULT 0,
    "TOTAL_COST_KRW"      numeric(14, 4),                -- NULL = 단가·환율 확인 필요
    "ERROR"               text
);

CREATE TABLE IF NOT EXISTS public."AI_AGENT_STEP" (
    "STEP_ID"         uuid PRIMARY KEY,
    "RUN_ID"          uuid NOT NULL REFERENCES public."AI_AGENT_RUN"("RUN_ID") ON DELETE CASCADE,
    "PARENT_STEP_ID"  uuid,
    "SEQ"             integer NOT NULL,
    "KIND"            character varying(20) NOT NULL,   -- guard | router | agent | tool | llm | finalize
    "NAME"            character varying(80) NOT NULL,   -- 에이전트 id / 도구 이름 / 모델 이름
    "AGENT_ID"        character varying(40),
    "PROVIDER"        character varying(20),
    "MODEL"           character varying(80),
    "INPUT_SUMMARY"   text,                             -- 가린 요약 (원문 전체 저장 안 함)
    "OUTPUT_SUMMARY"  text,
    "INPUT_TOKENS"    integer,                          -- API 응답 usage 그대로
    "OUTPUT_TOKENS"   integer,
    "COST_KRW"        numeric(14, 4),                   -- 단가 없으면 NULL
    "LATENCY_MS"      integer,
    "STARTED_AT"      timestamp without time zone NOT NULL DEFAULT now(),
    "ERROR"           text
);

CREATE INDEX IF NOT EXISTS idx_ai_agent_run_started ON public."AI_AGENT_RUN" ("STARTED_AT" DESC);
CREATE INDEX IF NOT EXISTS idx_ai_agent_run_parent  ON public."AI_AGENT_RUN" ("PARENT_RUN_ID");
CREATE INDEX IF NOT EXISTS idx_ai_agent_step_run    ON public."AI_AGENT_STEP" ("RUN_ID", "SEQ");
CREATE INDEX IF NOT EXISTS idx_ai_agent_step_agent  ON public."AI_AGENT_STEP" ("AGENT_ID", "STARTED_AT" DESC);

ALTER TABLE public."AI_LLM_CALL_LOG" ADD COLUMN IF NOT EXISTS "RUN_ID"  uuid;
ALTER TABLE public."AI_LLM_CALL_LOG" ADD COLUMN IF NOT EXISTS "STEP_ID" uuid;
CREATE INDEX IF NOT EXISTS idx_ai_llm_call_log_run ON public."AI_LLM_CALL_LOG" ("RUN_ID");

COMMENT ON TABLE public."AI_AGENT_RUN"  IS '에이전트 실행 기록 — 요청 1건 (entry: chat/fds/admin/eval)';
COMMENT ON TABLE public."AI_AGENT_STEP" IS '에이전트 실행 단계 — guard/router/agent/tool/llm/finalize';
COMMENT ON COLUMN public."AI_LLM_CALL_LOG"."RUN_ID"  IS 'AI_AGENT_RUN.RUN_ID (전환 전 행은 NULL)';
COMMENT ON COLUMN public."AI_LLM_CALL_LOG"."STEP_ID" IS 'AI_AGENT_STEP.STEP_ID — 이 호출을 한 llm 단계';

-- 확인
SELECT table_name, count(*) AS columns
  FROM information_schema.columns
 WHERE table_schema = 'public' AND table_name IN ('AI_AGENT_RUN', 'AI_AGENT_STEP')
 GROUP BY table_name;
SELECT column_name FROM information_schema.columns
 WHERE table_name = 'AI_LLM_CALL_LOG' AND column_name IN ('RUN_ID', 'STEP_ID');
