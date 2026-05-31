-- ===================================================================
-- 28_synth_sop_admin_only.sql — SYNTH_SOP 청크는 ADMIN 전용으로 강제 (RBAC 누수 차단)
-- ===================================================================
-- 문제:
--   AI_FAQ 의 SOURCE_TAG='SYNTH_SOP' (합성 직원 SOP) 인데 AUDIENCE_CD='BOTH' 로 들어간
--   20건이 USER 챗봇(/api/chatbot/messages) 검색에 잡혀 직원 톤 답변이 고객에게 누수.
--   대표 사례 FAQ #8845 "다온뱅크 상품 카탈로그 — 7. 자주 받는 질문 (직원용)" — 제목에
--   '직원용' 명시인데 BOTH 라 고객 챗봇이 가져갔음.
--
-- 원인:
--   update_admin_embeddings.py:34-35 에서 12-products-catalog / 13-user-screen-guide
--   두 운영 매뉴얼을 BOTH 로 매핑. 시드 단계 실수.
--
-- 정정:
--   SYNTH_SOP 인 모든 row 를 AUDIENCE_CD='ADMIN' 으로 강제.
--   시드 스크립트도 같이 ADMIN 으로 변경하여 재실행 시 같은 누수 재발 방지.
--
-- 인보리언트: SYNTH_SOP ⇒ AUDIENCE_CD='ADMIN' (예외 없음)
--
-- 멱등: 이미 ADMIN 인 row 는 변경 없음 (WHERE 조건이 자연 필터).
-- 적용:
--   docker exec -i bank-portfolio-postgres psql -U bank -d bank < db/28_synth_sop_admin_only.sql
-- ===================================================================

BEGIN;

UPDATE public."AI_FAQ"
   SET "AUDIENCE_CD" = 'ADMIN',
       "UPDATED_AT"  = NOW(),
       "UPDATED_BY"  = 'RBAC_FIX_28'
 WHERE "SOURCE_TAG" = 'SYNTH_SOP'
   AND "AUDIENCE_CD" <> 'ADMIN';

COMMIT;

DO $$
DECLARE
    leaked int;
    total_synth int;
BEGIN
    SELECT count(*) INTO leaked
      FROM public."AI_FAQ"
     WHERE "SOURCE_TAG"='SYNTH_SOP' AND "AUDIENCE_CD" <> 'ADMIN';
    SELECT count(*) INTO total_synth
      FROM public."AI_FAQ"
     WHERE "SOURCE_TAG"='SYNTH_SOP';
    RAISE NOTICE '28_synth_sop_admin_only.sql 적용 완료 — SYNTH_SOP 총 %건, ADMIN 외 누수 %건',
        total_synth, leaked;
END $$;
