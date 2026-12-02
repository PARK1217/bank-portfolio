"""AI 호출 기록 원문 정리 — 손으로 한 번 돌리는 명령.

  python -m app.scripts.purge_ai_call_text              # 보관 기간 지난 원문 비우기(워커와 같은 일)
  python -m app.scripts.purge_ai_call_text --backfill --dry-run   # db/32 이전 행 소급 정리: 건수만
  python -m app.scripts.purge_ai_call_text --backfill   # 회원 원문 비우기 + 데모·관리자 원문 가리기 (한 번만)

--backfill 은 지울 수 없는 작업(원문을 NULL 로)이라 라이브에서는 DB 백업과 사용자 OK 뒤에 돌린다.
값은 출력하지 않고 건수만 출력한다.
"""

from __future__ import annotations

import argparse
import asyncio

from app import db
from app.agents.tracing import check_schema
from app.service.ai_call_purge import backfill_existing, purge_once


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--days", type=int, default=None)
    a = ap.parse_args()
    await db.init_pool()
    pool = db.get_pool()
    await check_schema(pool)
    if a.backfill:
        print("backfill", await backfill_existing(pool, dry_run=a.dry_run))
    elif not a.dry_run:
        print("purge", await purge_once(pool, a.days))


if __name__ == "__main__":
    asyncio.run(main())
