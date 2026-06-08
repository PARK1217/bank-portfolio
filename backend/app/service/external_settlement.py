"""외부은행(KFTC/BOK) 정산 게이트웨이 — request-reply 시뮬레이션.

문제의식 (분산 트랜잭션의 in-doubt):
- 우리 쪽 출금은 이미 차감됐는데, 타행에 "정산해줘"를 던지고 **회신(ACK)이 안 오면**
  돈이 넘어갔는지 안 넘어갔는지 알 수 없다(미결/in-doubt).
- 이때 무응답을 "실패"로 단정하고 자동 환불하면, 상대는 이미 입금받았는데 우리도 복원 →
  **이중지급**. 그래서 무응답은 IN_DOUBT 로 두고 **재조회(reconciliation)로 진실을 확인**해야 한다.

이 모듈은 외부은행을 같은 프로세스에서 시뮬한다 (데모). 핵심:
- `_LEDGER` = 외부은행의 "진짜 처리 결과"(PROCESSED/REJECTED). ACK 가 유실돼도 진실은 여기 남는다.
- `request_settlement` : 정산 요청 후 회신 대기. SUCCESS / FAIL / None(무응답) 반환.
- `query_settlement`   : 대사 워커가 IN_DOUBT 건의 진실을 외부은행에 재조회.
- 컨슈머 2개: 외부은행 시뮬(req) + 호출자 reply(resolve_reply). 가이드 §2.4.

실 운영이라면 _LEDGER 자리에 외부 결제망/KFTC 원장 + 상태조회 API 가 온다.
"""

from __future__ import annotations

import asyncio
import random

import structlog

from . import kafka as kafka_svc

log = structlog.get_logger("external_settlement")

# 외부망 처리 지연 (settlement_type 별)
_DELAY_MS = {"KFTC_SMALL": (100, 500), "BOK_LARGE": (1_000, 3_000)}
# 외부은행이 "정상 처리"할 확률 (나머지는 정당한 거절 → REVERSED)
_PROCESS_SUCCESS_RATE = {"KFTC_SMALL": 0.97, "BOK_LARGE": 0.95}
# 처리 결과는 정해졌는데 회신(ACK)만 유실될 확률 → 호출자 timeout → IN_DOUBT (대사로 회수)
_LOST_ACK_RATE = 0.12
# 요청 자체가 외부망에서 유실될 확률 → 원장에도 안 남음 → 재조회해도 UNKNOWN → MANUAL_REVIEW
_LOST_REQUEST_RATE = 0.03

_SETTLE_TIMEOUT_SEC = 3.0
_QUERY_TIMEOUT_SEC = 2.0

# 외부은행 원장 — transfer_id -> "PROCESSED" | "REJECTED" (진짜 결과)
_LEDGER: dict[int, str] = {}


def _delay_for(settlement_type: str) -> float:
    lo, hi = _DELAY_MS.get(settlement_type, (100, 500))
    return random.uniform(lo, hi) / 1000.0


def _success_rate(settlement_type: str) -> float:
    return _PROCESS_SUCCESS_RATE.get(settlement_type, 0.97)


# ---------------------------------------------------------------------------
# 호출자 측 — 정산 요청 (request-reply)
# ---------------------------------------------------------------------------

async def request_settlement(transfer_id: int, settlement_type: str) -> str | None:
    """타행에 정산 요청 후 회신 대기.

    반환:
        "SUCCESS"  — 외부은행이 정상 처리 회신
        "FAIL"     — 외부은행이 거절 회신
        None       — 무응답(ACK 유실/timeout). 실패가 아니라 미결(IN_DOUBT) → 대사 필요.
    """
    correlation_id, future = kafka_svc.register_reply()
    payload = {
        "correlation_id": correlation_id,
        "kind": "SETTLE",
        "transfer_id": transfer_id,
        "settlement_type": settlement_type,
    }
    sent = await kafka_svc.send_event(
        kafka_svc.TOPIC_SETTLEMENT_BANK_REQ, payload, key=str(transfer_id)
    )
    if not sent:
        # 브로커 다운 — in-process 로 외부은행 시뮬 직접 수행 (graceful).
        kafka_svc.unregister_reply(correlation_id)
        return await _inprocess_settle(transfer_id, settlement_type)
    try:
        reply = await asyncio.wait_for(future, timeout=_SETTLE_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        kafka_svc.unregister_reply(correlation_id)
        log.warning("settlement_ack_timeout", transfer_id=transfer_id)
        return None
    return reply.get("outcome")


async def query_settlement(transfer_id: int) -> str | None:
    """대사(reconciliation) — IN_DOUBT 건이 외부은행에서 실제로 어떻게 됐는지 조회.

    반환:
        "PROCESSED" — 외부은행이 실제로 입금 처리함 → SETTLED 로 확정
        "REJECTED"  — 외부은행이 거절함 → REVERSED 로 확정
        None        — 아직 알 수 없음(요청 유실 등). 시간 초과 시 MANUAL_REVIEW.
    """
    correlation_id, future = kafka_svc.register_reply()
    payload = {
        "correlation_id": correlation_id,
        "kind": "QUERY",
        "transfer_id": transfer_id,
    }
    sent = await kafka_svc.send_event(
        kafka_svc.TOPIC_SETTLEMENT_BANK_REQ, payload, key=str(transfer_id)
    )
    if not sent:
        kafka_svc.unregister_reply(correlation_id)
        return _LEDGER.get(transfer_id)  # in-process 원장 직접 조회
    try:
        reply = await asyncio.wait_for(future, timeout=_QUERY_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        kafka_svc.unregister_reply(correlation_id)
        return None
    outcome = reply.get("outcome")
    return None if outcome in (None, "UNKNOWN") else outcome


# ---------------------------------------------------------------------------
# in-process fallback (Kafka 다운 시) — 외부은행 시뮬을 직접 실행
# ---------------------------------------------------------------------------

async def _inprocess_settle(transfer_id: int, settlement_type: str) -> str | None:
    await asyncio.sleep(_delay_for(settlement_type))
    truth = _decide_truth(transfer_id, settlement_type)
    if truth is None:  # 요청 유실
        return None
    if random.random() < _LOST_ACK_RATE:  # ACK 유실
        log.warning("settlement_inprocess_ack_lost", transfer_id=transfer_id, truth=truth)
        return None
    return "SUCCESS" if truth == "PROCESSED" else "FAIL"


def _decide_truth(transfer_id: int, settlement_type: str) -> str | None:
    """외부은행의 진짜 처리 결과를 결정·기록 (멱등). 요청 유실이면 None(원장에 안 남김)."""
    if transfer_id in _LEDGER:
        return _LEDGER[transfer_id]
    if random.random() < _LOST_REQUEST_RATE:
        return None
    truth = "PROCESSED" if random.random() < _success_rate(settlement_type) else "REJECTED"
    _LEDGER[transfer_id] = truth
    return truth


# ---------------------------------------------------------------------------
# 외부은행 시뮬 컨슈머 — req 토픽 (kind=SETTLE|QUERY)
# ---------------------------------------------------------------------------

async def handle_external_bank_settlement(event: dict) -> None:
    """transfer.settlement.bank.requested 컨슈머 — 외부은행 회신 시뮬레이션."""
    correlation_id = event.get("correlation_id")
    kind = event.get("kind")
    transfer_id = event.get("transfer_id")
    if not correlation_id or transfer_id is None:
        log.warning("settlement_bank_req_missing_fields", event=event)
        return
    transfer_id = int(transfer_id)

    if kind == "QUERY":
        # 대사 조회 — 원장의 진실을 그대로 회신 (없으면 UNKNOWN).
        await asyncio.sleep(random.uniform(0.03, 0.12))
        truth = _LEDGER.get(transfer_id)
        await _reply(correlation_id, transfer_id, truth or "UNKNOWN")
        return

    # kind == SETTLE
    settlement_type = event.get("settlement_type", "KFTC_SMALL")
    await asyncio.sleep(_delay_for(settlement_type))
    truth = _decide_truth(transfer_id, settlement_type)
    if truth is None:
        # 요청 자체가 유실 — 원장에 안 남고 회신도 안 함 (호출자 timeout → IN_DOUBT,
        # 대사에서도 UNKNOWN → 결국 MANUAL_REVIEW).
        log.warning("settlement_bank_request_lost", transfer_id=transfer_id)
        return
    if random.random() < _LOST_ACK_RATE:
        # 처리는 됐는데 ACK 유실 — 호출자 timeout → IN_DOUBT. 진실은 원장에 남아 대사로 회수됨.
        log.warning("settlement_bank_ack_lost", transfer_id=transfer_id, truth=truth)
        return
    await _reply(correlation_id, transfer_id, "SUCCESS" if truth == "PROCESSED" else "FAIL")


async def _reply(correlation_id: str, transfer_id: int, outcome: str) -> None:
    await kafka_svc.send_event(
        kafka_svc.TOPIC_SETTLEMENT_BANK_REPLY,
        {"correlation_id": correlation_id, "transfer_id": transfer_id, "outcome": outcome},
        key=correlation_id,
    )


# ---------------------------------------------------------------------------
# reply 컨슈머 — Future resolve
# ---------------------------------------------------------------------------

async def handle_external_bank_settlement_reply(event: dict) -> None:
    correlation_id = event.get("correlation_id")
    if not correlation_id:
        log.warning("settlement_bank_reply_missing_correlation_id", event=event)
        return
    kafka_svc.resolve_reply(correlation_id, event)
