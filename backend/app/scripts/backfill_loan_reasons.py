"""AI_LOAN_DECISION.REASONS_JSON 백필 — SHAP 사유가 비어 있는 결정에 채운다.

SHAP 설명 기능(db/29) 도입 이전에 생성된 결정(시드 포함)은 REASONS_JSON 이 NULL 이다.
저장된 FEATURES_JSON 으로 SHAP 사유를 재계산해 채운다. 모델 재학습 후에도 다시 돌리면
기존 결정의 사유가 새 모델 기준으로 갱신된다(멱등 — 항상 덮어씀).

실행:
    docker compose exec backend python -m app.scripts.backfill_loan_reasons
    docker compose exec backend python -m app.scripts.backfill_loan_reasons --all   # 전부 재계산
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

import asyncpg

from ..service.loan_decision import _build_reasons


async def main() -> None:
    only_missing = "--all" not in sys.argv
    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        raise SystemExit("DATABASE_URL 환경변수 필요")

    conn = await asyncpg.connect(dsn)
    try:
        where = (
            '"REASONS_JSON" IS NULL OR jsonb_array_length("REASONS_JSON") = 0'
            if only_missing
            else "TRUE"
        )
        rows = await conn.fetch(
            'SELECT "DECISION_ID", "MODEL_VERSION", "FEATURES_JSON" '
            f'FROM public."AI_LOAN_DECISION" WHERE ({where}) AND "DELETE_YN" = \'N\''
        )
        print(f"대상 결정: {len(rows)}건 ({'미보유만' if only_missing else '전체'})")

        updated = 0
        for r in rows:
            features = r["FEATURES_JSON"]
            if isinstance(features, str):
                features = json.loads(features)
            model_key = r["MODEL_VERSION"] or "loan_xgb_v1"
            reasons = _build_reasons(model_key, features)
            if not reasons:
                continue
            await conn.execute(
                'UPDATE public."AI_LOAN_DECISION" '
                'SET "REASONS_JSON" = $1::jsonb, "UPDATED_AT" = NOW() '
                'WHERE "DECISION_ID" = $2',
                json.dumps(reasons, ensure_ascii=False),
                r["DECISION_ID"],
            )
            updated += 1
        print(f"갱신 완료: {updated}건")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
