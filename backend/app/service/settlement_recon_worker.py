"""정산 대사(reconciliation) 워커 — 완료 이벤트가 안 온 미결 이체 회수.

이벤트 기반 정산에서 대부분은 `settlement.completed` 로 곧 종결된다. 그런데 완료 이벤트가
유실되거나 요청 자체가 외부망에서 사라지면 이체가 PENDING 에 머문다(출금은 차감된 채).
이 워커가 주기적으로 그런 '과경과 미결' 건을 찾아:

1. PENDING 이 _RECON_AFTER_SEC 넘게 안 끝났으면 → IN_DOUBT 로 표시하고 외부은행에
   `query_settlement`(QUERY) 를 **다시 던진다**. 외부은행이 진실을 알면 완료 이벤트를
   재발행 → handle_settlement_completed 가 종결한다. (대사도 같은 완료 경로로 합류)
2. _MAX_INDOUBT_SEC 넘게도 확정이 안 되면 → MANUAL_REVIEW + 운영자 알림(수동 처리).

핵심: 무응답을 '실패'로 단정해 자동 환불하지 않는다(이중지급 방지). 진실은 재조회로만 확정.
Kafka 다운 시에는 in-process 로 외부은행 원장을 직접 조회해 종결한다 (graceful).
"""

from __future__ import annotations

import asyncio
from datetime import datetime

import structlog

from ..db import get_pool
from . import external_settlement as ext
from .transfer import _finalize_settlement, _mark_in_doubt, _settlement_is_terminal

log = structlog.get_logger("settlement_recon")

_TICK_INTERVAL_SEC = 5.0
# 완료 이벤트가 이 시간 넘게 안 오면 미결로 보고 재조회 시작 (정상 정산 시간보다 넉넉히).
_RECON_AFTER_SEC = 8.0
# 재조회로도 이 시간 넘게 확정 안 되면 운영자 수동 처리로 에스컬레이션.
_MAX_INDOUBT_SEC = 30.0


async def _fetch_overdue() -> list[dict]:
    """완료 이벤트가 안 온 채 과경과한 PENDING/IN_DOUBT 정산 건."""
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            'SELECT t."TRANSFER_ID", t."SETTLEMENT_STATUS", t."SETTLEMENT_REQUESTED_AT" '
            'FROM public."TRANSFER" t '
            'WHERE t."TRANSFER_STATUS_CD" = \'PENDING\' '
            "  AND t.\"SETTLEMENT_STATUS\" IN ('PENDING', 'REQUESTED', 'IN_DOUBT') "
            '  AND t."SETTLEMENT_REQUESTED_AT" IS NOT NULL '
            '  AND t."SETTLEMENT_REQUESTED_AT" < (NOW() - make_interval(secs => $1))',
            float(_RECON_AFTER_SEC),
        )
    return [dict(r) for r in rows]


async def _mark_manual_review(transfer_id: int) -> None:
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            'UPDATE public."TRANSFER" '
            'SET "SETTLEMENT_STATUS" = \'MANUAL_REVIEW\', "SETTLEMENT_ERROR_CODE" = \'RECON_TIMEOUT\' '
            'WHERE "TRANSFER_ID" = $1 AND "TRANSFER_STATUS_CD" = \'PENDING\' '
            "  AND \"SETTLEMENT_STATUS\" IN ('PENDING', 'REQUESTED', 'IN_DOUBT')",
            transfer_id,
        )


async def _resolve_one(row: dict, now: datetime) -> str:
    transfer_id = int(row["TRANSFER_ID"])
    if await _settlement_is_terminal(transfer_id):
        return "already_terminal"

    requested_at = row.get("SETTLEMENT_REQUESTED_AT")
    elapsed = (now - requested_at).total_seconds() if isinstance(requested_at, datetime) else 0.0

    # 너무 오래 미확정 → 운영자 수동 처리.
    if elapsed >= _MAX_INDOUBT_SEC:
        await _mark_manual_review(transfer_id)
        log.critical("recon_escalated_manual_review", transfer_id=transfer_id, elapsed_sec=int(elapsed))
        return "manual_review"

    # 미결 표시 + 외부은행에 재조회(QUERY). 진실을 알면 완료 이벤트 재발행 → 완료 컨슈머가 종결.
    if row.get("SETTLEMENT_STATUS") != "IN_DOUBT":
        await _mark_in_doubt(transfer_id)
    sent = await ext.publish_settlement_query(transfer_id)
    if not sent:
        # Kafka 다운 — in-process 로 원장 조회해 직접 종결.
        outcome = ext.inprocess_query(transfer_id)
        if outcome:
            await _finalize_settlement(transfer_id, outcome)
            return "settled" if outcome == "SETTLED" else "reversed"
    return "requeried"


async def tick_once() -> dict[str, int]:
    rows = await _fetch_overdue()
    stats: dict[str, int] = {"scanned": len(rows)}
    now = datetime.now()
    for row in rows:
        try:
            label = await _resolve_one(row, now)
            stats[label] = stats.get(label, 0) + 1
        except Exception:
            log.exception("recon_row_failed", transfer_id=row.get("TRANSFER_ID"))
    return stats


async def run() -> None:
    """무한 루프 — lifespan 의 background task 로 시작."""
    log.info("settlement_recon_worker_started", tick_sec=_TICK_INTERVAL_SEC)
    try:
        while True:
            try:
                stats = await tick_once()
                if stats.get("scanned"):
                    log.info("settlement_recon_tick", **stats)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("settlement_recon_tick_failed")
            await asyncio.sleep(_TICK_INTERVAL_SEC)
    except asyncio.CancelledError:
        log.info("settlement_recon_worker_stopped")
        raise
