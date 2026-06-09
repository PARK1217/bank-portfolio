"""이체 본체 서비스 — TR-001 / TR-002 / TR-003.

가이드 §2 의사코드 기반. 현 단계는 **당행이체(INTRA_BANK)만 처리**.
타행(KFTC/BOK) 3-tier + Kafka 발행은 후속 작업.

핵심 보장:
- 멱등성 (가이드 §3.4): TRANSFER.IDEMPOTENCY_KEY UNIQUE + 재호출 시 기존 응답 재구성
- 잔액 동시성 (가이드 §3.5): SELECT FOR UPDATE + atomic UPDATE
- Deadlock 회피: 양쪽 계좌 잠금을 account_no 사전순 정렬

v53 settlement_* 컬럼은 미적용 — 응답의 settlement_type/status는 코드에서 결정.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime

import structlog

from ..db import get_pool
from ..errors import (
    E_BALANCE_INSUFFICIENT,
    E_IDEMPOTENCY_CONFLICT,
    E_NOT_FOUND,
    E_UNAUTHORIZED,
    E_VALIDATION,
)
from ..exceptions import AuthError, BusinessError, ConflictError, NotFoundError
from .account import fetch_account, issue_tx_token, resolve_account_token
from .auth.passwords import verify_password
from .favorite_account import touch_use as _favorite_touch_use
from .notification import insert_notification as _insert_notification
from .token import TokenService

log = structlog.get_logger("transfer")

# 본행 코드 — 임시 상수. 운영 시 settings.BANK_CODE로 외부화.
OWN_BANK_CODE = "098"

# 가이드 §0 — 10억 이상은 BOK-Wire+ (RTGS) 채널.
LARGE_AMOUNT_THRESHOLD = 1_000_000_000

# 외부 결제망 정산 시뮬은 service/external_settlement.py 가 담당 (request-reply + 원장).


def _is_bok_wire_open_now(now: datetime | None = None) -> bool:
    """한국은행 거액결제망(BOK-Wire+) 운영시간: 평일 09:00 ~ 17:30 (KST)."""
    # 컨테이너 TZ=Asia/Seoul 로 고정 (docker-compose.yml) → datetime.now() 가 곧 KST.
    now = now or datetime.now()
    if now.weekday() >= 5:  # 토(5)/일(6)
        return False
    if now.hour < 9:
        return False
    if now.hour > 17:
        return False
    if now.hour == 17 and now.minute >= 30:
        return False
    return True


@dataclass
class TransferResult:
    transfer_id: int
    tx_id_withdraw: int
    settlement_type: str       # INTRA_BANK / KFTC_SMALL / BOK_LARGE
    settlement_status: str     # SETTLED / PENDING
    requested_at: datetime
    completed_at: datetime | None
    idempotent_replay: bool


def _now_str() -> str:
    return datetime.now().strftime("%Y%m%d%H%M%S")


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.strptime(s[:14], "%Y%m%d%H%M%S")
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 비밀번호/PIN 검증 (CUSTOMER.SIMPLE_PIN 우선, PASSWORD fallback)
# ---------------------------------------------------------------------------

async def _verify_pin_or_password(customer_no: int, secret: str) -> None:
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            'SELECT "PASSWORD", "SIMPLE_PIN" FROM public."CUSTOMER" WHERE "CUSTOMER_NO" = $1',
            customer_no,
        )
    if row is None:
        raise AuthError(E_UNAUTHORIZED, "유효하지 않은 세션입니다.")
    if row["SIMPLE_PIN"] and verify_password(secret, row["SIMPLE_PIN"]):
        return
    if row["PASSWORD"] and verify_password(secret, row["PASSWORD"]):
        return
    raise AuthError(E_UNAUTHORIZED, "비밀번호 또는 OTP가 올바르지 않습니다.")


# ---------------------------------------------------------------------------
# 멱등성 — 기존 TRANSFER 조회
# ---------------------------------------------------------------------------

async def _find_by_idempotency(idem_key: str) -> dict | None:
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            'SELECT "TRANSFER_ID", "WITHDRAW_ACCOUNT_NO", "DEPOSIT_ACCOUNT_NO", '
            '       "TRANSFER_AMOUNT", "REQUEST_DATETIME", "COMPLETE_DATETIME", '
            '       "TRANSFER_TYPE_CD", "TRANSFER_STATUS_CD" '
            'FROM public."TRANSFER" WHERE "IDEMPOTENCY_KEY" = $1',
            idem_key,
        )
    if row is None:
        return None
    return dict(row)


# ---------------------------------------------------------------------------
# 메인 흐름
# ---------------------------------------------------------------------------

async def execute_transfer(
    *,
    user_customer_no: int,
    from_account_no: str,
    to_bank_cd: str,
    to_account_no: str,
    to_holder_name: str | None,
    amount_krw: int,
    withdraw_memo: str | None,
    deposit_memo: str | None,
    password_or_otp: str,
    idempotency_key: str,
    tokens: TokenService,
) -> TransferResult:
    """이체 실행 (당행이체만). 멱등성 보장."""

    # 1. 멱등성 — 기존 TRANSFER 있으면 응답 재구성
    existing = await _find_by_idempotency(idempotency_key)
    if existing is not None:
        if (
            existing["WITHDRAW_ACCOUNT_NO"] != from_account_no
            or existing["DEPOSIT_ACCOUNT_NO"] != to_account_no
            or int(existing["TRANSFER_AMOUNT"] or 0) != amount_krw
        ):
            raise ConflictError(
                E_IDEMPOTENCY_CONFLICT,
                "같은 키로 다른 페이로드의 이체가 이미 존재합니다.",
            )
        # 재구성 — TX 토큰 발급은 출금 거래(TRANSACTION) 기반
        tx_id = await _find_withdraw_tx_id(int(existing["TRANSFER_ID"]))
        if tx_id is None:
            raise BusinessError(E_VALIDATION, "이전 이체의 거래 기록을 찾을 수 없습니다.")
        # tx_token 재발급 (사용자별 토큰 신규 발급은 무해)
        return TransferResult(
            transfer_id=int(existing["TRANSFER_ID"]),
            tx_id_withdraw=tx_id,
            settlement_type=_settle_type_for(existing["TRANSFER_TYPE_CD"]),
            settlement_status=_settle_status_for(existing["TRANSFER_STATUS_CD"]),
            requested_at=_parse_dt(existing["REQUEST_DATETIME"]) or datetime.now(),
            completed_at=_parse_dt(existing["COMPLETE_DATETIME"]),
            idempotent_replay=True,
        )

    # 2. 비밀번호/PIN 검증
    await _verify_pin_or_password(user_customer_no, password_or_otp)

    # 3. 출금계좌 본인 검증
    from_acct = await fetch_account(from_account_no, user_customer_no)

    # 3-1. 입금계좌·예금주 사전 검증 (당행은 즉시, 타행은 Kafka request-reply / §2.4).
    #      미존재면 422 거부. 타행 검증 타임아웃·브로커 다운 시는 진행 허용
    #      (UX: 비동기 결제망에서 추후 reverse 되도록 — 기존 흐름 유지).
    from .account_verify import verify_account as _verify_to_account

    verify_res = await _verify_to_account(to_bank_cd, to_account_no)
    if not verify_res["exists"] and verify_res.get("error") is None:
        raise BusinessError(
            E_VALIDATION,
            "입금 계좌를 찾을 수 없습니다. 은행·계좌번호를 다시 확인해 주세요.",
        )
    # 예금주 입력값과 회신값 불일치 시 경고만 — 실제 차단은 클라이언트 confirm 화면.
    if (
        verify_res["exists"]
        and to_holder_name
        and verify_res.get("holder_name")
        and to_holder_name.strip() != verify_res["holder_name"]
    ):
        log.warning(
            "transfer_holder_name_mismatch",
            entered=to_holder_name,
            verified=verify_res["holder_name"],
            bank=to_bank_cd,
        )

    # 4. 결제 채널 3-tier 분기 (가이드 §2.1).
    if to_bank_cd == OWN_BANK_CODE:
        settlement_type = "INTRA_BANK"
    elif amount_krw >= LARGE_AMOUNT_THRESHOLD:
        settlement_type = "BOK_LARGE"
        if not _is_bok_wire_open_now():
            raise BusinessError(
                "E_BOK_WIRE_CLOSED",
                "한국은행 거액결제망 운영시간 외입니다. (평일 09:00~17:30)",
            )
    else:
        settlement_type = "KFTC_SMALL"

    if settlement_type == "INTRA_BANK":
        result = await _process_intra_bank(
            from_account_no=from_account_no,
            to_account_no=to_account_no,
            to_bank_cd=to_bank_cd,
            to_holder_name=to_holder_name,
            amount_krw=amount_krw,
            withdraw_memo=withdraw_memo,
            deposit_memo=deposit_memo,
            idempotency_key=idempotency_key,
        )
    else:
        result = await _process_inter_bank(
            from_account_no=from_account_no,
            to_bank_cd=to_bank_cd,
            to_account_no=to_account_no,
            to_holder_name=to_holder_name,
            amount_krw=amount_krw,
            withdraw_memo=withdraw_memo,
            deposit_memo=deposit_memo,
            idempotency_key=idempotency_key,
            settlement_type=settlement_type,
            customer_no=user_customer_no,
        )

    # 이체 완료 알림 + 자주쓰는계좌 use_count 갱신 (실패해도 main 흐름 영향 X).
    try:
        await _post_transfer_hooks(
            customer_no=user_customer_no,
            result=result,
            to_bank_cd=to_bank_cd,
            to_account_no=to_account_no,
            amount_krw=amount_krw,
        )
    except Exception:
        log.exception("post_transfer_hooks_failed", transfer_id=result.transfer_id)

    return result


async def _post_transfer_hooks(
    *,
    customer_no: int,
    result: "TransferResult",
    to_bank_cd: str,
    to_account_no: str,
    amount_krw: int,
) -> None:
    if result.settlement_status == "SETTLED":
        title = "이체 완료"
        body = f"{amount_krw:,}원이 정상 이체되었습니다."
    elif result.settlement_status == "PENDING":
        title = "이체 요청 접수"
        body = f"{amount_krw:,}원 이체가 정산 대기 중입니다."
    else:
        title = "이체 처리"
        body = f"이체 상태: {result.settlement_status}"

    await _insert_notification(
        customer_no,
        type_cd="TRANSFER",
        title=title,
        body=body,
        link_url="/dashboard",
        reference_id=result.transfer_id,
        reference_type="TRANSFER",
    )
    await _favorite_touch_use(customer_no, to_account_no, to_bank_cd)
    # FDS 분류기 파이프라인 (룰+ML+LLM) — 출금 TRANSACTION_ID 를 payload 에 담아 비동기 평가.
    # Kafka 미가동 시 send_event 가 False — in-process fallback 으로 직접 호출 (시연 안정).
    if result.settlement_status in ("SETTLED", "PENDING") and result.tx_id_withdraw:
        payload = {
            "transaction_id": result.tx_id_withdraw,
            "customer_no": customer_no,
            "settlement_status": result.settlement_status,
        }
        try:
            from . import kafka as _kafka_svc
            sent = await _kafka_svc.send_event(
                _kafka_svc.TOPIC_FDS_TRANSACTION_DETECTED, payload
            )
            if not sent:
                from . import fds_pipeline as _fds
                await _fds.evaluate_transaction(transaction_id=result.tx_id_withdraw)
        except Exception:
            log.exception("fds_publish_failed", tx_id=result.tx_id_withdraw)


# ---------------------------------------------------------------------------
# 당행이체 — 단일 트랜잭션 즉시 처리
# ---------------------------------------------------------------------------

async def _process_intra_bank(
    *,
    from_account_no: str,
    to_account_no: str,
    to_bank_cd: str,
    to_holder_name: str | None,
    amount_krw: int,
    withdraw_memo: str | None,
    deposit_memo: str | None,
    idempotency_key: str,
) -> TransferResult:
    if from_account_no == to_account_no:
        raise BusinessError(E_VALIDATION, "출금계좌와 입금계좌가 같습니다.")

    pool = get_pool()
    now_str = _now_str()
    now_dt = datetime.now()

    # Deadlock 회피 — account_no 사전순으로 잠금
    lock_first, lock_second = sorted([from_account_no, to_account_no])

    async with pool.acquire() as conn:
        async with conn.transaction():
            # 출금/입금 계좌 사전순 잠금
            rows = await conn.fetch(
                'SELECT "ACCOUNT_NO", "CUSTOMER_NO", "BALANCE", "ACCOUNT_STATUS_CD", '
                '       "ACCOUNT_TYPE_CD", "ACCOUNT_HOLDER_NAME", "DELETE_YN" '
                'FROM public."ACCOUNT" WHERE "ACCOUNT_NO" IN ($1, $2) FOR UPDATE',
                lock_first,
                lock_second,
            )
            by_no = {r["ACCOUNT_NO"]: r for r in rows}
            from_row = by_no.get(from_account_no)
            to_row = by_no.get(to_account_no)

            if from_row is None or from_row["DELETE_YN"] == "Y":
                raise NotFoundError(E_NOT_FOUND, "출금 계좌를 찾을 수 없습니다.")
            if to_row is None or to_row["DELETE_YN"] == "Y":
                raise NotFoundError(E_NOT_FOUND, "입금 계좌를 찾을 수 없습니다.")

            # 출금계좌 타입 가드 — 정기예금/적금/대출 계좌는 출금 불가.
            # (마이너스통장은 SAVING 타입이므로 허용.)
            from_type = (from_row["ACCOUNT_TYPE_CD"] or "").upper()
            if from_type in ("DEPOSIT", "INSTALL", "INSTALLMENT", "LOAN"):
                raise BusinessError(
                    E_VALIDATION,
                    "정기예금·적금·대출 계좌에서는 이체 출금을 할 수 없습니다.",
                )

            from_balance = int(from_row["BALANCE"] or 0)
            to_balance = int(to_row["BALANCE"] or 0)
            if from_balance < amount_krw:
                raise BusinessError(
                    E_BALANCE_INSUFFICIENT,
                    "잔액이 부족합니다.",
                    details={"balance": from_balance, "amount": amount_krw},
                )

            # TRANSFER INSERT — IDEMPOTENCY_KEY UNIQUE 가정. 충돌 시 ConflictError로 전환.
            # v53 settlement_* 컬럼도 동시 채움 (DB와 API 응답 갈라짐 방지).
            try:
                transfer_memo = withdraw_memo or deposit_memo
                transfer_id = await conn.fetchval(
                    'INSERT INTO public."TRANSFER" ('
                    '  "WITHDRAW_ACCOUNT_NO", "WITHDRAW_BANK_CD", "WITHDRAW_HOLDER_NAME", '
                    '  "DEPOSIT_ACCOUNT_NO", "DEPOSIT_BANK_CD", "DEPOSIT_HOLDER_NAME", '
                    '  "ENTERED_HOLDER_NAME", "HOLDER_MATCH_YN", '
                    '  "TRANSFER_AMOUNT", "FEE", '
                    '  "REQUEST_DATETIME", "COMPLETE_DATETIME", '
                    '  "TRANSFER_TYPE_CD", "TRANSFER_STATUS_CD", '
                    '  "SETTLEMENT_TYPE", "SETTLEMENT_STATUS", '
                    '  "SETTLEMENT_REQUESTED_AT", "SETTLEMENT_COMPLETED_AT", '
                    '  "WITHDRAW_MEMO", "DEPOSIT_MEMO", "TRANSFER_MEMO", '
                    '  "IDEMPOTENCY_KEY", "CANCEL_YN", "DELETE_YN"'
                    ') VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $11, '
                    "          'INTRA', 'SETTLED', 'INTRA_BANK', 'SETTLED', "
                    "          NOW(), NOW(), "
                    "          $12, $13, $14, $15, 'N', 'N') "
                    'RETURNING "TRANSFER_ID"',
                    from_account_no,
                    OWN_BANK_CODE,
                    from_row["ACCOUNT_HOLDER_NAME"],
                    to_account_no,
                    to_bank_cd,
                    to_row["ACCOUNT_HOLDER_NAME"],
                    to_holder_name,
                    "Y" if (to_holder_name and to_holder_name == to_row["ACCOUNT_HOLDER_NAME"]) else "N",
                    amount_krw,
                    0,
                    now_str,
                    withdraw_memo,
                    deposit_memo,
                    transfer_memo,
                    idempotency_key,
                )
            except Exception as e:
                # UniqueViolation 등 — 멱등성 race condition
                msg = str(e)
                if "IDEMPOTENCY" in msg.upper() or "duplicate" in msg.lower():
                    raise ConflictError(
                        E_IDEMPOTENCY_CONFLICT,
                        "동일한 멱등성 키로 이체가 동시 처리되었습니다.",
                    ) from e
                raise

            # TRANSACTION 2건 — 출금(-X) 통장엔 withdraw_memo, 입금(+X) 통장엔 deposit_memo
            tx_id_withdraw = await conn.fetchval(
                'INSERT INTO public."TRANSACTION" ('
                '  "ACCOUNT_NO", "TX_DATETIME", "TX_TYPE_CD", "TX_AMOUNT", '
                '  "POST_TX_BALANCE", "COUNTERPART_ACCOUNT_NO", "COUNTERPART_BANK_CD", '
                '  "COUNTERPART_HOLDER_NAME", "OWN_BANK_YN", "TX_STATUS_CD", '
                '  "TRANSFER_ID", "TX_MEMO", "CANCEL_YN"'
                ") VALUES ($1, $2, 'WITHDRAW', $3, $4, $5, $6, $7, 'Y', 'COMPLETE', "
                "          $8, $9, 'N') "
                'RETURNING "TRANSACTION_ID"',
                from_account_no,
                now_str,
                -amount_krw,
                from_balance - amount_krw,
                to_account_no,
                to_bank_cd,
                to_row["ACCOUNT_HOLDER_NAME"],
                transfer_id,
                withdraw_memo,
            )
            await conn.execute(
                'INSERT INTO public."TRANSACTION" ('
                '  "ACCOUNT_NO", "TX_DATETIME", "TX_TYPE_CD", "TX_AMOUNT", '
                '  "POST_TX_BALANCE", "COUNTERPART_ACCOUNT_NO", "COUNTERPART_BANK_CD", '
                '  "COUNTERPART_HOLDER_NAME", "OWN_BANK_YN", "TX_STATUS_CD", '
                '  "TRANSFER_ID", "TX_MEMO", "CANCEL_YN"'
                ") VALUES ($1, $2, 'DEPOSIT', $3, $4, $5, $6, $7, 'Y', 'COMPLETE', "
                "          $8, $9, 'N')",
                to_account_no,
                now_str,
                amount_krw,
                to_balance + amount_krw,
                from_account_no,
                OWN_BANK_CODE,
                from_row["ACCOUNT_HOLDER_NAME"],
                transfer_id,
                deposit_memo,
            )

            # ACCOUNT BALANCE atomic UPDATE
            await conn.execute(
                'UPDATE public."ACCOUNT" SET "BALANCE" = "BALANCE" - $1, '
                '"LAST_TX_DATETIME" = $2 WHERE "ACCOUNT_NO" = $3',
                amount_krw,
                now_str,
                from_account_no,
            )
            await conn.execute(
                'UPDATE public."ACCOUNT" SET "BALANCE" = "BALANCE" + $1, '
                '"LAST_TX_DATETIME" = $2 WHERE "ACCOUNT_NO" = $3',
                amount_krw,
                now_str,
                to_account_no,
            )

    log.info(
        "intra_bank_transfer_settled",
        transfer_id=transfer_id,
        amount=amount_krw,
    )

    return TransferResult(
        transfer_id=int(transfer_id),
        tx_id_withdraw=int(tx_id_withdraw),
        settlement_type="INTRA_BANK",
        settlement_status="SETTLED",
        requested_at=now_dt,
        completed_at=now_dt,
        idempotent_replay=False,
    )


# ---------------------------------------------------------------------------
# 타행이체 — 출금 즉시 + 외부 결제망 시뮬레이션 비동기 정산
# ---------------------------------------------------------------------------

async def _process_inter_bank(
    *,
    from_account_no: str,
    to_bank_cd: str,
    to_account_no: str,
    to_holder_name: str | None,
    amount_krw: int,
    withdraw_memo: str | None,
    deposit_memo: str | None,
    idempotency_key: str,
    settlement_type: str,
    customer_no: int,
) -> TransferResult:
    """타행 소액(KFTC) / 거액(BOK) 공통 진입.
    출금은 즉시 차감 + TRANSFER status=PENDING 으로 기록 → background task 가 정산.
    가이드 §2.3 의사코드 기반.
    """
    pool = get_pool()
    now_str = _now_str()
    now_dt = datetime.now()
    type_cd = "KFTC" if settlement_type == "KFTC_SMALL" else "BOK"

    async with pool.acquire() as conn:
        async with conn.transaction():
            from_row = await conn.fetchrow(
                'SELECT "ACCOUNT_NO", "BALANCE", "ACCOUNT_HOLDER_NAME", "DELETE_YN" '
                'FROM public."ACCOUNT" WHERE "ACCOUNT_NO" = $1 FOR UPDATE',
                from_account_no,
            )
            if from_row is None or from_row["DELETE_YN"] == "Y":
                raise NotFoundError(E_NOT_FOUND, "출금 계좌를 찾을 수 없습니다.")
            from_balance = int(from_row["BALANCE"] or 0)
            if from_balance < amount_krw:
                raise BusinessError(
                    E_BALANCE_INSUFFICIENT,
                    "잔액이 부족합니다.",
                    details={"balance": from_balance, "amount": amount_krw},
                )

            try:
                transfer_memo = withdraw_memo or deposit_memo
                transfer_id = await conn.fetchval(
                    'INSERT INTO public."TRANSFER" ('
                    '  "WITHDRAW_ACCOUNT_NO", "WITHDRAW_BANK_CD", "WITHDRAW_HOLDER_NAME", '
                    '  "DEPOSIT_ACCOUNT_NO", "DEPOSIT_BANK_CD", '
                    '  "ENTERED_HOLDER_NAME", "TRANSFER_AMOUNT", "FEE", '
                    '  "REQUEST_DATETIME", "TRANSFER_TYPE_CD", "TRANSFER_STATUS_CD", '
                    '  "SETTLEMENT_TYPE", "SETTLEMENT_STATUS", "SETTLEMENT_REQUESTED_AT", '
                    '  "WITHDRAW_MEMO", "DEPOSIT_MEMO", "TRANSFER_MEMO", '
                    '  "IDEMPOTENCY_KEY", "CANCEL_YN", "DELETE_YN"'
                    ") VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, 'PENDING', "
                    "          $11, 'PENDING', NOW(), "
                    "          $12, $13, $14, $15, 'N', 'N') "
                    'RETURNING "TRANSFER_ID"',
                    from_account_no,
                    OWN_BANK_CODE,
                    from_row["ACCOUNT_HOLDER_NAME"],
                    to_account_no,
                    to_bank_cd,
                    to_holder_name,
                    amount_krw,
                    0,
                    now_str,
                    type_cd,
                    settlement_type,  # KFTC_SMALL / BOK_LARGE
                    withdraw_memo,
                    deposit_memo,
                    transfer_memo,
                    idempotency_key,
                )
            except Exception as e:
                if "duplicate" in str(e).lower() or "IDEMPOTENCY" in str(e).upper():
                    raise ConflictError(
                        E_IDEMPOTENCY_CONFLICT,
                        "동일한 멱등성 키로 이체가 동시 처리되었습니다.",
                    ) from e
                raise

            # 출금 거래만 즉시 기록 (입금 거래는 정산 완료 후).
            tx_id_withdraw = await conn.fetchval(
                'INSERT INTO public."TRANSACTION" ('
                '  "ACCOUNT_NO", "TX_DATETIME", "TX_TYPE_CD", "TX_AMOUNT", '
                '  "POST_TX_BALANCE", "COUNTERPART_ACCOUNT_NO", "COUNTERPART_BANK_CD", '
                '  "COUNTERPART_HOLDER_NAME", "OWN_BANK_YN", "TX_STATUS_CD", '
                '  "TRANSFER_ID", "TX_MEMO", "CANCEL_YN"'
                ") VALUES ($1, $2, 'WITHDRAW', $3, $4, $5, $6, $7, 'N', 'PENDING', "
                "          $8, $9, 'N') "
                'RETURNING "TRANSACTION_ID"',
                from_account_no,
                now_str,
                -amount_krw,
                from_balance - amount_krw,
                to_account_no,
                to_bank_cd,
                to_holder_name,
                transfer_id,
                withdraw_memo,
            )
            await conn.execute(
                'UPDATE public."ACCOUNT" SET "BALANCE" = "BALANCE" - $1, '
                '"LAST_TX_DATETIME" = $2 WHERE "ACCOUNT_NO" = $3',
                amount_krw,
                now_str,
                from_account_no,
            )

    # 트랜잭션 커밋 후 Kafka 결제망 토픽 발행 (가이드 §2.4 / §3.3 트랜잭션 경계).
    # Kafka 미가동 시 send_event 가 False 리턴 → 즉시 in-process fallback (데모 안정성).
    from . import kafka as kafka_svc

    event_payload = {
        "transfer_id": int(transfer_id),
        "from_account_no": from_account_no,
        "amount_krw": amount_krw,
        "settlement_type": settlement_type,
        "customer_no": customer_no,
        "requested_at": now_str,
    }
    sent = await kafka_svc.send_event(
        kafka_svc.TOPIC_SETTLEMENT_REQUESTED,
        event_payload,
        key=str(transfer_id),
    )
    if not sent:
        asyncio.create_task(handle_settlement_requested(event_payload))

    log.info(
        "inter_bank_transfer_pending",
        transfer_id=transfer_id,
        amount=amount_krw,
        settlement_type=settlement_type,
    )

    return TransferResult(
        transfer_id=int(transfer_id),
        tx_id_withdraw=int(tx_id_withdraw),
        settlement_type=settlement_type,
        settlement_status="PENDING",
        requested_at=now_dt,
        completed_at=None,
        idempotent_replay=False,
    )


async def handle_settlement_requested(event: dict) -> None:
    """Kafka `transfer.settlement.requested` 컨슈머 — 외부은행에 정산 요청을 **던지고 끝**.

    이벤트 기반(event-driven): 응답을 블로킹으로 기다리지 않는다. 외부은행이 처리 후
    `transfer.settlement.completed` 를 발행하면 handle_settlement_completed 가 종결한다.
    - 결과 회수 = 완료 이벤트 (논블로킹)
    - 미처리 재시도 = 카프카 at-least-once 재전달
    - 완료 이벤트/요청 유실 = settlement_recon_worker 의 대사
    Kafka 미가동 시에는 완료 이벤트를 쓸 수 없으므로 in-process 로 직접 종결한다 (graceful).
    """
    transfer_id = int(event["transfer_id"])
    settlement_type = event["settlement_type"]

    # 멱등 가드 — at-least-once 재전달 대비. 이미 종결이면 skip. (외부은행 원장도 transfer_id 멱등)
    if await _settlement_is_terminal(transfer_id):
        log.info("settlement_already_terminal_skip", transfer_id=transfer_id)
        return

    from . import external_settlement as ext

    sent = await ext.publish_settlement_request(transfer_id, settlement_type)
    if sent:
        # 완료 이벤트가 SETTLED/REVERSED 로 종결. 지금은 PENDING 유지 (논블로킹).
        log.info("settlement_request_published", transfer_id=transfer_id)
        return
    # Kafka 다운 — in-process 로 처리해 직접 종결. 무응답이면 PENDING 유지(대사가 회수).
    outcome = await ext.inprocess_settle(transfer_id, settlement_type)
    if outcome:
        await _finalize_settlement(transfer_id, outcome)
    else:
        log.warning("settlement_inprocess_in_doubt", transfer_id=transfer_id)


async def handle_settlement_completed(event: dict) -> None:
    """Kafka `transfer.settlement.completed` 컨슈머 — 외부은행 완료 이벤트로 정산 종결.

    초기 정산 요청이든 대사 QUERY 든 같은 완료 이벤트로 합류해 여기서 한 곳에서 종결한다.
    """
    transfer_id = event.get("transfer_id")
    outcome = event.get("outcome")
    if transfer_id is None or outcome not in ("SETTLED", "REVERSED"):
        log.warning("settlement_completed_ignored", event=event)
        return
    await _finalize_settlement(int(transfer_id), outcome)


async def _finalize_settlement(transfer_id: int, outcome: str) -> None:
    """완료(SETTLED/REVERSED) 확정 — 완료 이벤트 컨슈머와 in-process fallback 의 공용 종결 경로.

    멱등: 이미 종결됐으면 아무것도 안 함. 종결이 아니면 DB 에서 계좌·금액·고객을 보강해 처리.
    """
    if await _settlement_is_terminal(transfer_id):
        return
    ctx = await _fetch_settlement_ctx(transfer_id)
    if ctx is None:
        log.warning("settlement_ctx_missing", transfer_id=transfer_id)
        return
    amount = int(ctx["TRANSFER_AMOUNT"] or 0)
    from_account_no = ctx["WITHDRAW_ACCOUNT_NO"]
    customer_no = ctx["CUSTOMER_NO"]
    if outcome == "SETTLED":
        await _mark_settled(transfer_id)
        log.info("inter_bank_settled", transfer_id=transfer_id)
        await _notify_settlement(
            customer_no, transfer_id, "이체 완료",
            f"{amount:,}원 이체가 정산 완료되었습니다.",
        )
    else:  # REVERSED
        await _reverse_transfer(transfer_id, from_account_no, amount)
        log.warning("inter_bank_reversed", transfer_id=transfer_id)
        await _notify_settlement(
            customer_no, transfer_id, "이체 실패 — 자금 반환",
            f"{amount:,}원 이체가 외부 결제망 거절로 실패했습니다. 출금액은 자동 복원되었습니다.",
        )


async def _fetch_settlement_ctx(transfer_id: int) -> dict | None:
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            'SELECT t."WITHDRAW_ACCOUNT_NO", t."TRANSFER_AMOUNT", a."CUSTOMER_NO" '
            'FROM public."TRANSFER" t '
            'LEFT JOIN public."ACCOUNT" a ON a."ACCOUNT_NO" = t."WITHDRAW_ACCOUNT_NO" '
            'WHERE t."TRANSFER_ID" = $1',
            transfer_id,
        )
    return dict(row) if row is not None else None


async def _notify_settlement(customer_no: int | None, transfer_id: int, title: str, body: str) -> None:
    if customer_no is None:
        return
    try:
        await _insert_notification(
            int(customer_no), type_cd="TRANSFER", title=title, body=body,
            link_url="/dashboard", reference_id=transfer_id, reference_type="TRANSFER",
        )
    except Exception:
        log.exception("settle_notification_failed", transfer_id=transfer_id)


async def _mark_in_doubt(transfer_id: int) -> None:
    """무응답 정산을 미결(IN_DOUBT) 로 표시. 출금은 복원하지 않는다 (이중지급 방지).

    TRANSFER_STATUS_CD 는 PENDING 그대로 두고 SETTLEMENT_STATUS 만 IN_DOUBT 로.
    이미 종결된 건은 건드리지 않음 (대사·재전달 경합 가드).
    """
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            'UPDATE public."TRANSFER" '
            'SET "SETTLEMENT_STATUS" = \'IN_DOUBT\' '
            'WHERE "TRANSFER_ID" = $1 AND "TRANSFER_STATUS_CD" = \'PENDING\' '
            '  AND "SETTLEMENT_STATUS" NOT IN (\'SETTLED\', \'REVERSED\')',
            transfer_id,
        )


async def _settlement_is_terminal(transfer_id: int) -> bool:
    """이미 정산 종결(SETTLED/REVERSED)된 이체인지 — 재전달 멱등 가드용."""
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            'SELECT "TRANSFER_STATUS_CD" FROM public."TRANSFER" WHERE "TRANSFER_ID" = $1',
            transfer_id,
        )
    return row is not None and row["TRANSFER_STATUS_CD"] in ("SETTLED", "REVERSED")


async def _mark_settled(transfer_id: int) -> None:
    """정산 완료 — TRANSFER status + COMPLETE_DATETIME 갱신, 출금 거래 status 갱신."""
    now_str = _now_str()
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                'UPDATE public."TRANSFER" SET "TRANSFER_STATUS_CD" = \'SETTLED\', '
                '"COMPLETE_DATETIME" = $1, '
                '"SETTLEMENT_STATUS" = \'SETTLED\', "SETTLEMENT_COMPLETED_AT" = NOW() '
                'WHERE "TRANSFER_ID" = $2',
                now_str,
                transfer_id,
            )
            await conn.execute(
                'UPDATE public."TRANSACTION" SET "TX_STATUS_CD" = \'COMPLETE\' '
                'WHERE "TRANSFER_ID" = $1',
                transfer_id,
            )


async def _reverse_transfer(
    transfer_id: int, from_account_no: str, amount_krw: int
) -> None:
    """역분개 (가이드 §2.5) — 출금 복원 + TRANSFER status=REVERSED."""
    now_str = _now_str()
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            # 멱등 — 이미 REVERSED 면 skip
            cur = await conn.fetchrow(
                'SELECT "TRANSFER_STATUS_CD" FROM public."TRANSFER" '
                'WHERE "TRANSFER_ID" = $1 FOR UPDATE',
                transfer_id,
            )
            if cur is None or cur["TRANSFER_STATUS_CD"] == "REVERSED":
                return

            from_row = await conn.fetchrow(
                'SELECT "BALANCE" FROM public."ACCOUNT" WHERE "ACCOUNT_NO" = $1 FOR UPDATE',
                from_account_no,
            )
            new_balance = int(from_row["BALANCE"] or 0) + amount_krw
            await conn.execute(
                'INSERT INTO public."TRANSACTION" ('
                '  "ACCOUNT_NO", "TX_DATETIME", "TX_TYPE_CD", "TX_AMOUNT", '
                '  "POST_TX_BALANCE", "OWN_BANK_YN", "TX_STATUS_CD", "TX_MEMO", '
                '  "TRANSFER_ID", "CANCEL_YN", "ORIGINAL_TX_REF"'
                ") VALUES ($1, $2, 'REVERSAL', $3, $4, 'Y', 'COMPLETE', $5, $6, 'N', $7)",
                from_account_no,
                now_str,
                amount_krw,
                new_balance,
                f"REVERSAL of transfer #{transfer_id}",
                transfer_id,
                transfer_id,
            )
            await conn.execute(
                'UPDATE public."ACCOUNT" SET "BALANCE" = "BALANCE" + $1, '
                '"LAST_TX_DATETIME" = $2 WHERE "ACCOUNT_NO" = $3',
                amount_krw,
                now_str,
                from_account_no,
            )
            await conn.execute(
                'UPDATE public."TRANSFER" SET "TRANSFER_STATUS_CD" = \'REVERSED\', '
                '"COMPLETE_DATETIME" = $1, '
                '"SETTLEMENT_STATUS" = \'REVERSED\', "SETTLEMENT_COMPLETED_AT" = NOW() '
                'WHERE "TRANSFER_ID" = $2',
                now_str,
                transfer_id,
            )


# ---------------------------------------------------------------------------
# 코드 매핑 헬퍼
# ---------------------------------------------------------------------------

def _settle_type_for(cd: str | None) -> str:
    return {"INTRA": "INTRA_BANK", "KFTC": "KFTC_SMALL", "BOK": "BOK_LARGE"}.get(
        cd or "", cd or "INTRA_BANK"
    )


def _settle_status_for(cd: str | None) -> str:
    return cd or "SETTLED"


async def _find_withdraw_tx_id(transfer_id: int) -> int | None:
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            'SELECT "TRANSACTION_ID" FROM public."TRANSACTION" '
            'WHERE "TRANSFER_ID" = $1 AND "TX_TYPE_CD" = \'WITHDRAW\' LIMIT 1',
            transfer_id,
        )
    return int(row["TRANSACTION_ID"]) if row else None


# ---------------------------------------------------------------------------
# 조회 — TR-003
# ---------------------------------------------------------------------------

@dataclass
class TransferRow:
    transfer_id: int
    withdraw_account_no: str
    withdraw_bank_cd: str | None
    withdraw_bank_name: str | None
    withdraw_holder_name: str | None
    deposit_account_no: str
    deposit_bank_cd: str | None
    deposit_bank_name: str | None
    deposit_holder_name: str | None
    amount: int
    fee: int
    withdraw_memo: str | None
    deposit_memo: str | None
    request_dt: datetime | None
    complete_dt: datetime | None
    transfer_type_cd: str | None
    transfer_status_cd: str | None
    counterpart_approval_no: str | None


async def fetch_transfer_by_tx(tx_id: int, customer_no: int) -> TransferRow:
    """tx_id → TRANSACTION.TRANSFER_ID → TRANSFER 조회. 본인 검증."""
    pool = get_pool()
    async with pool.acquire() as conn:
        tx = await conn.fetchrow(
            'SELECT t."TRANSFER_ID", t."ACCOUNT_NO" '
            'FROM public."TRANSACTION" t '
            'JOIN public."ACCOUNT" a ON a."ACCOUNT_NO" = t."ACCOUNT_NO" '
            'WHERE t."TRANSACTION_ID" = $1 AND a."CUSTOMER_NO" = $2 '
            '  AND a."DELETE_YN" = \'N\'',
            tx_id,
            customer_no,
        )
        if tx is None or tx["TRANSFER_ID"] is None:
            raise NotFoundError(E_NOT_FOUND, "이체 내역을 찾을 수 없습니다.")
        tr = await conn.fetchrow(
            'SELECT "TRANSFER_ID", "WITHDRAW_ACCOUNT_NO", "WITHDRAW_BANK_CD", '
            '"WITHDRAW_BANK_NAME", "WITHDRAW_HOLDER_NAME", "DEPOSIT_ACCOUNT_NO", '
            '"DEPOSIT_BANK_CD", "DEPOSIT_BANK_NAME", "DEPOSIT_HOLDER_NAME", '
            '"TRANSFER_AMOUNT", "FEE", "WITHDRAW_MEMO", "DEPOSIT_MEMO", '
            '"TRANSFER_MEMO", "REQUEST_DATETIME", '
            '"COMPLETE_DATETIME", "TRANSFER_TYPE_CD", "TRANSFER_STATUS_CD", '
            '"COUNTERPART_APPROVAL_NO" '
            'FROM public."TRANSFER" WHERE "TRANSFER_ID" = $1',
            tx["TRANSFER_ID"],
        )
    if tr is None:
        raise NotFoundError(E_NOT_FOUND, "이체 내역을 찾을 수 없습니다.")
    return TransferRow(
        transfer_id=int(tr["TRANSFER_ID"]),
        withdraw_account_no=tr["WITHDRAW_ACCOUNT_NO"],
        withdraw_bank_cd=tr["WITHDRAW_BANK_CD"],
        withdraw_bank_name=tr["WITHDRAW_BANK_NAME"],
        withdraw_holder_name=tr["WITHDRAW_HOLDER_NAME"],
        deposit_account_no=tr["DEPOSIT_ACCOUNT_NO"],
        deposit_bank_cd=tr["DEPOSIT_BANK_CD"],
        deposit_bank_name=tr["DEPOSIT_BANK_NAME"],
        deposit_holder_name=tr["DEPOSIT_HOLDER_NAME"],
        amount=int(tr["TRANSFER_AMOUNT"] or 0),
        fee=int(tr["FEE"] or 0),
        # 분리 컬럼 우선, 없으면 (구 데이터) TRANSFER_MEMO 로 폴백
        withdraw_memo=tr["WITHDRAW_MEMO"] or tr["TRANSFER_MEMO"],
        deposit_memo=tr["DEPOSIT_MEMO"] or tr["TRANSFER_MEMO"],
        request_dt=_parse_dt(tr["REQUEST_DATETIME"]),
        complete_dt=_parse_dt(tr["COMPLETE_DATETIME"]),
        transfer_type_cd=tr["TRANSFER_TYPE_CD"],
        transfer_status_cd=tr["TRANSFER_STATUS_CD"],
        counterpart_approval_no=tr["COUNTERPART_APPROVAL_NO"],
    )