-- 29_loan_decision_reasons.sql
-- AI_LOAN_DECISION 에 SHAP 설명(거절/승인 사유) 영구화 컬럼 추가.
-- 추론 시 건별 SHAP 기여도 TOP 피처를 REASONS_JSON 에 저장 →
-- 관리자 화면이 "왜 이 점수가 나왔는지"(거절 사유 고지)를 보여줄 수 있다.
-- 멱등: 이미 있으면 무시.

ALTER TABLE public."AI_LOAN_DECISION"
    ADD COLUMN IF NOT EXISTS "REASONS_JSON" jsonb;

COMMENT ON COLUMN public."AI_LOAN_DECISION"."REASONS_JSON" IS
    'SHAP 건별 피처 기여도 TOP-N. [{feature, value, shap, direction}] direction=+ 승인쪽 / - 반려쪽';
