"""AI_FAQ 중 EMBEDDING 이 비어 있는 ACTIVE row 만 골라 임베딩 채움 (증분, 비파괴).

HITL 루프(KNOWLEDGE_GAP 피드백 → FAQ 초안 → 승인) 의 마지막 단계 — 승인 후
이 스크립트를 돌려야 신규 AI_FAQ row 가 벡터 검색에 잡힌다.

실행:
    docker exec bank-portfolio-backend python -m app.scripts.embed_missing

설계 의도:
- 기존 build_embeddings.py / build_admin_embeddings.py 는 TRUNCATE / DELETE 패턴이라
  승인본을 함께 날린다 — 그 두 스크립트는 시드 재구축 용도로만 사용.
- 이 스크립트는 멱등 (여러 번 돌려도 NULL 만 갱신, 기존 EMBEDDING 보존).
- 임베딩 추론을 API 트랜잭션 안에서 하지 않는 원칙 유지 (관리자 승인은 즉시,
  색인은 배치) — faq-feedback-loop-hitl 메모리 참고.

벡터 인덱스(ivfflat) 는 그대로 둔다. 추가 row 수가 적으면 기존 centroid 로 충분히
검색되고, 적재가 누적되어 distribution 이 바뀌면 별도 REINDEX 권장.
"""

from __future__ import annotations

import asyncio
import os

import asyncpg
from sentence_transformers import SentenceTransformer


MODEL_NAME = "jhgan/ko-sroberta-multitask"
BATCH_SIZE = 16


def _vec_literal(vec) -> str:
    """numpy/list → pgvector 텍스트 리터럴. INSERT/UPDATE 시 `$N::vector` 캐스트와 함께."""
    return "[" + ",".join(f"{float(x):.6f}" for x in vec) + "]"


async def main() -> None:
    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        raise SystemExit("DATABASE_URL 환경변수 필요")

    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch(
            'SELECT "FAQ_ID", "QUESTION", "ANSWER", "SOURCE_TAG", "AUDIENCE_CD" '
            'FROM public."AI_FAQ" '
            'WHERE "EMBEDDING" IS NULL '
            "  AND \"STATUS_CD\" = 'ACTIVE' "
            "  AND \"DELETE_YN\" = 'N' "
            'ORDER BY "FAQ_ID"'
        )
        if not rows:
            print("임베딩이 비어 있는 ACTIVE FAQ row 없음 — 처리할 것 없습니다.")
            return

        print(f"대상 row: {len(rows)} 건")
        for r in rows[:10]:
            print(
                f"  FAQ_ID={r['FAQ_ID']:<6} "
                f"AUD={r['AUDIENCE_CD']:<5} TAG={(r['SOURCE_TAG'] or '-'):<10} "
                f"Q={(r['QUESTION'] or '')[:50]}"
            )
        if len(rows) > 10:
            print(f"  … 외 {len(rows) - 10} 건")

        print(f"임베딩 모델 로드: {MODEL_NAME}")
        model = SentenceTransformer(MODEL_NAME)
        dim = model.get_sentence_embedding_dimension()
        if dim != 768:
            raise SystemExit(f"모델 차원 불일치: {dim} (AI_FAQ.EMBEDDING 은 vector(768))")

        texts = [
            f"{(r['QUESTION'] or '').strip()}\n{(r['ANSWER'] or '').strip()}"
            for r in rows
        ]
        print(f"임베딩 추론 중 ({len(texts)} 건, batch={BATCH_SIZE})…")
        embeddings = model.encode(
            texts,
            normalize_embeddings=True,
            show_progress_bar=False,
            batch_size=BATCH_SIZE,
        )

        ok = 0
        for r, emb in zip(rows, embeddings):
            await conn.execute(
                'UPDATE public."AI_FAQ" SET '
                '  "EMBEDDING" = $1::vector, '
                '  "UPDATED_AT" = NOW(), '
                "  \"UPDATED_BY\" = 'EMBED_MISSING' "
                'WHERE "FAQ_ID" = $2 AND "EMBEDDING" IS NULL',
                _vec_literal(emb),
                int(r["FAQ_ID"]),
            )
            ok += 1
        print(f"UPDATE 완료: {ok}/{len(rows)} 건")

        remaining = await conn.fetchval(
            'SELECT count(*) FROM public."AI_FAQ" '
            "WHERE \"EMBEDDING\" IS NULL AND \"STATUS_CD\" = 'ACTIVE' AND \"DELETE_YN\" = 'N'"
        )
        print(f"임베딩 미적용 ACTIVE row 잔여: {remaining}")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
