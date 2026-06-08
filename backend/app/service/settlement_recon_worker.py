"""정산 대사(reconciliation) 워커 — 미결(IN_DOUBT) 이체 회수.

타행 정산에서 ACK 가 유실되면 handle_settlement_requested 가 그 건을 IN_DOUBT 로 남긴다
(출금은 차감된 채). 이 워커가 주기적으로 외부은행에 "그 거래 실제로 어떻게 됐어?"를
재조회(query_settlement)해서 확정한다:

- PROCESSED → SETTLED  (상대가 실제로 받았음 — 환불하면 이중지급이므로 절대 안 함)
- REJECTED  → REVERSED (상대가 거절 — 보상 트랜잭션으로 출금 복원)
- UNKNOWN 가 일정 시간(_MAX_INDOUBT_SEC) 이상 지속 → MANUAL_REVIEW + 운영자 알림(수동 처리)

lifespan 백그라운드 태스크. auto_transfer_worker 와 같은 run()/tick_once() 패턴.
"""

from __future__ import annotations

import asyncio
from datetime import datetime

import structlog

from ..db import get_pool
from .external_settlement import query_settlement
from .notification import insert_notification
from .transfer import _mark_settled, _reverse_transfer, _settlement_is_terminal

log = structlog.get_logger("settlement_recon")

_TICK_INTERVAL_SEC = 5.0
# IN_DOUBT 가 이 시간 넘게 확정 안 되면 운영자 수동 처리로 에스컬레이션.
_MAX_INDOUBT_SEC = 20.0


async def _fetch_in_doubt() -> list[dict]:
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            'SELECT t."TRANSFER_ID", t."SETTLEMENT_TYPE", t."WITHDRAW_ACCOUNT_NO", '
            '       t."TRANSFER_AMOUNT", t."SETTLEMENT_REQUESTED_AT", a."CUSTOMER_NO" '
            'FROM public."TRANSFER" t '
            'LEFT JOIN public."ACCOUNT" a ON a."ACCOUNT_NO" = t."WITHDRAW_ACCOUNT_NO" '
            'WHERE t."SETTLEMENT_STATUS" = \'IN_DOUBT\' '
            '  AND t."TRANSFER_STATUS_CD" = \'PENDING\''
        )
    return [dict(r) for r in rows]


async def _mark_manual_review(transfer_id: int) -> None:
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            'UPDATE public."TRANSFER" '
            'SET "SETTLEMENT_STATUS" = \'MANUAL_REVIEW\', "SETTLEMENT_ERROR_CODE" = \'RECON_TIMEOUT\' '
            'WHERE "TRANSFER_ID" = $1 AND "SETTLEMENT_STATUS" = \'IN_DOUBT\'',
            transfer_id,
        )


async def _notify(customer_no: int | None, transfer_id: int, title: str, body: str) -> None:
    if customer_no is None:
        return
    try:
        await insert_notification(
            int(customer_no), type_cd="TRANSFER", title=title, body=body,
            link_url="/dashboard", reference_id=transfer_id, reference_type="TRANSFER",
        )
    except Exception:
        log.exception("recon_notification_failed", transfer_id=transfer_id)


async def _resolve_one(row: dict, now: datetime) -> str:
    transfer_id = int(row["TRANSFER_ID"])
    # 경합 가드 — 그 사이 다른 경로가 종결했으면 skip.
    if await _settlement_is_terminal(transfer_id):
        return "already_terminal"

    truth = await query_settlement(transfer_id)
    if truth == "PROCESSED":
        await _mark_settled(transfer_id)
        log.info("recon_settled", transfer_id=transfer_id)
        await _notify(
            row.get("CUSTOMER_NO"), transfer_id, "이체 완료",
            f"{int(row['TRANSFER_AMOUNT'] or 0):,}원 이체가 정산 완료(지연 확인)되었습니다.",
        )
        return "settled"
    if truth == "REJECTED":
        await _reverse_transfer(
            transfer_id, row["WITHDRAW_ACCOUNT_NO"], int(row["TRANSFER_AMOUNT"] or 0)
        )
        log.warning("recon_reversed", transfer_id=transfer_id)
        await _notify(
            row.get("CUSTOMER_NO"), transfer_id, "이체 실패 — 자금 반환",
            f"{int(row['TRANSFER_AMOUNT'] or 0):,}원 이체가 외부 결제망에서 거절되어 출금액이 복원되었습니다.",
        )
        return "reversed"

    # UNKNOWN — 아직 진실 확인 불가. 너무 오래되면 운영자 수동 처리로 넘김.
    requested_at = row.get("SETTLEMENT_REQUESTED_AT")
    elapsed = (now - requested_at).total_seconds() if isinstance(requested_at, datetime) else 0.0
    if elapsed >= _MAX_INDOUBT_SEC:
        await _mark_manual_review(transfer_id)
        log.critical("recon_escalated_manual_review", transfer_id=transfer_id, elapsed_sec=int(elapsed))
        await _notify(
            row.get("CUSTOMER_NO"), transfer_id, "이체 처리 지연 — 확인 중",
            "외부 결제망 응답 지연으로 이체 결과를 확인 중입니다. 처리 완료 시 다시 알려드립니다.",
        )
        return "manual_review"
    return "retry"


async def tick_once() -> dict[str, int]:
    rows = await _fetch_in_doubt()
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
