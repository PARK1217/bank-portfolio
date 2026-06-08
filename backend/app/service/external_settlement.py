"""외부은행(KFTC/BOK) 정산 게이트웨이 — 이벤트 기반(event-driven) 시뮬레이션.

설계 노트 (왜 request-reply 가 아니라 이벤트 기반인가):
- 카프카에서 정산 결과를 **동기 request-reply(Future+timeout)** 로 기다리면, 정산 컨슈머가
  응답이 올 때까지 블로킹돼 처리량이 깎이고, Future 는 메모리에만 있어 프로세스 재시작에 취약하다.
- 그래서 정산 요청은 **던지고 끝**(논블로킹). 외부은행이 처리 후 **완료 이벤트**
  `transfer.settlement.completed` 를 발행하고, 전용 컨슈머(handle_settlement_completed)가
  그 이벤트로 SETTLED/REVERSED 를 종결한다. "처리될 때까지 재시도"는 카프카의
  at-least-once 재전달이, "결과 회수"는 완료 이벤트가, "그래도 유실된 잔여 건"은
  대사 워커(reconciliation)가 담당한다.

토픽
- `transfer.settlement.bank.requested` — 외부은행에 보내는 요청. kind=SETTLE(정산) | QUERY(대사 조회)
- `transfer.settlement.completed`      — 외부은행이 발행하는 완료 이벤트 {transfer_id, outcome}

원장(_LEDGER) = 외부은행의 "진짜 처리 결과". 완료 이벤트가 유실돼도 진실은 여기 남아
대사 QUERY 로 회수된다. 실 운영이라면 외부 결제망/KFTC 원장 + 상태조회 API 가 온다.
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
# 처리 결과는 정해졌는데 완료 이벤트(ACK)만 유실될 확률 → 완료 안 옴 → 대사로 회수
_LOST_ACK_RATE = 0.12
# 요청 자체가 외부망에서 유실될 확률 → 원장에도 안 남음 → 대사해도 UNKNOWN → MANUAL_REVIEW
_LOST_REQUEST_RATE = 0.03

# 외부은행 원장 — transfer_id -> "PROCESSED" | "REJECTED" (진짜 결과)
_LEDGER: dict[int, str] = {}

# 원장 결과 → 최종 정산 상태
_OUTCOME = {"PROCESSED": "SETTLED", "REJECTED": "REVERSED"}


def _delay_for(settlement_type: str) -> float:
    lo, hi = _DELAY_MS.get(settlement_type, (100, 500))
    return random.uniform(lo, hi) / 1000.0


def _success_rate(settlement_type: str) -> float:
    return _PROCESS_SUCCESS_RATE.get(settlement_type, 0.97)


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
# 호출자 측 — 논블로킹 발행 (요청/대사조회). 결과는 완료 이벤트로 비동기 수신.
# ---------------------------------------------------------------------------

async def publish_settlement_request(transfer_id: int, settlement_type: str) -> bool:
    """타행에 정산 요청 발행 후 즉시 리턴. 결과는 settlement.completed 로 돌아온다."""
    return await kafka_svc.send_event(
        kafka_svc.TOPIC_SETTLEMENT_BANK_REQ,
        {"kind": "SETTLE", "transfer_id": transfer_id, "settlement_type": settlement_type},
        key=str(transfer_id),
    )


async def publish_settlement_query(transfer_id: int) -> bool:
    """대사 — 외부은행에 '그 거래 어떻게 됐어?' 재조회 발행. 외부은행이 알면 완료 이벤트 재발행."""
    return await kafka_svc.send_event(
        kafka_svc.TOPIC_SETTLEMENT_BANK_REQ,
        {"kind": "QUERY", "transfer_id": transfer_id},
        key=str(transfer_id),
    )


# ---------------------------------------------------------------------------
# in-process fallback (Kafka 다운 시) — 완료 이벤트를 못 쓰므로 결과를 직접 반환
# ---------------------------------------------------------------------------

async def inprocess_settle(transfer_id: int, settlement_type: str) -> str | None:
    """반환: "SETTLED" | "REVERSED" | None(무응답=미결)."""
    await asyncio.sleep(_delay_for(settlement_type))
    truth = _decide_truth(transfer_id, settlement_type)
    if truth is None:
        return None
    if random.random() < _LOST_ACK_RATE:
        log.warning("settlement_inprocess_ack_lost", transfer_id=transfer_id, truth=truth)
        return None
    return _OUTCOME[truth]


def inprocess_query(transfer_id: int) -> str | None:
    """대사 in-process 조회. 반환: "SETTLED" | "REVERSED" | None(UNKNOWN)."""
    truth = _LEDGER.get(transfer_id)
    return _OUTCOME[truth] if truth else None


# ---------------------------------------------------------------------------
# 외부은행 시뮬 컨슈머 — req 토픽 (kind=SETTLE|QUERY) → 완료 이벤트 발행
# ---------------------------------------------------------------------------

async def handle_external_bank_settlement(event: dict) -> None:
    """transfer.settlement.bank.requested 컨슈머 — 외부은행 시뮬레이션."""
    kind = event.get("kind")
    transfer_id = event.get("transfer_id")
    if transfer_id is None:
        log.warning("settlement_bank_req_missing_transfer_id", event=event)
        return
    transfer_id = int(transfer_id)

    if kind == "QUERY":
        # 대사 조회 — 원장의 진실을 완료 이벤트로 재발행 (없으면 아무것도 안 함 → UNKNOWN).
        await asyncio.sleep(random.uniform(0.03, 0.12))
        truth = _LEDGER.get(transfer_id)
        if truth:
            await _emit_completion(transfer_id, _OUTCOME[truth])
        else:
            log.info("settlement_query_unknown", transfer_id=transfer_id)
        return

    # kind == SETTLE
    settlement_type = event.get("settlement_type", "KFTC_SMALL")
    await asyncio.sleep(_delay_for(settlement_type))
    truth = _decide_truth(transfer_id, settlement_type)
    if truth is None:
        # 요청 유실 — 원장에도 안 남고 완료 이벤트도 없음 (호출자 PENDING 유지 → 대사 → MANUAL_REVIEW).
        log.warning("settlement_bank_request_lost", transfer_id=transfer_id)
        return
    if random.random() < _LOST_ACK_RATE:
        # 처리는 됐는데 완료 이벤트 유실 — 진실은 원장에 남아 대사 QUERY 로 회수됨.
        log.warning("settlement_bank_ack_lost", transfer_id=transfer_id, truth=truth)
        return
    await _emit_completion(transfer_id, _OUTCOME[truth])


async def _emit_completion(transfer_id: int, outcome: str) -> None:
    await kafka_svc.send_event(
        kafka_svc.TOPIC_SETTLEMENT_COMPLETED,
        {"transfer_id": transfer_id, "outcome": outcome},
        key=str(transfer_id),
    )
