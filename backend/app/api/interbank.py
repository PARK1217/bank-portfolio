"""중앙금융섭(KFTC Hub) 연동 콜백 — 다온뱅크를 참가은행으로 노출.

허브가 호출하는 콜백 2종 (헤더 X-KFTC-Key = 다온뱅크 api_key, 검증은 선택):
  POST /api/interbank/inquiry  {account_no}                       → {account_no, holder_name} (없으면 404)
  POST /api/interbank/deposit  {to_account, amount_krw, from_*, tran_id, ...} → {ok, holder_name}

허브 등록 시 callback_url = http://localhost:8001/api/interbank (허브와 같은 호스트) 또는
공개 주소(https://daon-user.chobihome.site/api/interbank) 로 등록.
"""
from __future__ import annotations

import os
from datetime import datetime

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..db import get_pool

router = APIRouter(prefix="/interbank", tags=["interbank"])
log = structlog.get_logger("interbank")

# 설정 시 허브 콜백 인증(X-KFTC-Key) 검증. 미설정이면 통과(데모).
_KFTC_KEY = os.getenv("KFTC_API_KEY", "")


def _auth(request: Request) -> bool:
    if not _KFTC_KEY:
        return True
    return request.headers.get("X-KFTC-Key") == _KFTC_KEY


@router.post("/inquiry")
async def inquiry(body: dict, request: Request):
    if not _auth(request):
        return JSONResponse(status_code=401, content={"error": "허브 인증 실패"})
    account_no = str(body.get("account_no", "")).strip()
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            'SELECT "ACCOUNT_HOLDER_NAME" FROM public."ACCOUNT" '
            'WHERE "ACCOUNT_NO" = $1 AND "DELETE_YN" = \'N\' '
            'AND "ACCOUNT_STATUS_CD" <> \'CLOSED\'',
            account_no,
        )
    if not row or not row["ACCOUNT_HOLDER_NAME"]:
        return JSONResponse(status_code=404, content={"error": "계좌를 찾을 수 없습니다"})
    return {"account_no": account_no, "holder_name": row["ACCOUNT_HOLDER_NAME"]}


@router.post("/deposit")
async def deposit(body: dict, request: Request):
    if not _auth(request):
        return JSONResponse(status_code=401, content={"ok": False, "reason": "허브 인증 실패"})
    account_no = str(body.get("to_account", "")).strip()
    try:
        amount = int(body.get("amount_krw"))
    except (TypeError, ValueError):
        return {"ok": False, "reason": "amount_krw 오류"}
    if amount <= 0:
        return {"ok": False, "reason": "금액 오류"}
    from_bank = str(body.get("from_bank", "")).strip()
    from_bank_name = str(body.get("from_bank_name", "") or body.get("from_bank", "")).strip()
    from_account = str(body.get("from_account", "")).strip()
    from_holder = str(body.get("from_holder", "")).strip()
    memo = str(body.get("memo", "") or "타행 입금").strip()
    now = datetime.now().strftime("%Y%m%d%H%M%S")

    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                'SELECT "ACCOUNT_HOLDER_NAME", "BALANCE" FROM public."ACCOUNT" '
                'WHERE "ACCOUNT_NO" = $1 AND "DELETE_YN" = \'N\' '
                'AND "ACCOUNT_STATUS_CD" <> \'CLOSED\' FOR UPDATE',
                account_no,
            )
            if row is None:
                return {"ok": False, "reason": "수취 계좌를 찾을 수 없습니다"}
            new_balance = int(row["BALANCE"] or 0) + amount
            await conn.execute(
                'UPDATE public."ACCOUNT" SET "BALANCE" = $1, "LAST_TX_DATETIME" = $2 '
                'WHERE "ACCOUNT_NO" = $3',
                new_balance, now, account_no,
            )
            await conn.execute(
                'INSERT INTO public."TRANSACTION" ('
                '  "ACCOUNT_NO", "TX_DATETIME", "TX_TYPE_CD", "TX_AMOUNT", "POST_TX_BALANCE", '
                '  "COUNTERPART_ACCOUNT_NO", "COUNTERPART_BANK_CD", "COUNTERPART_BANK_NAME", '
                '  "COUNTERPART_HOLDER_NAME", "OWN_BANK_YN", "TX_STATUS_CD", "TX_MEMO", "CANCEL_YN"'
                ") VALUES ($1,$2,'DEPOSIT',$3,$4,$5,$6,$7,$8,'N','COMPLETE',$9,'N')",
                account_no, now, amount, new_balance,
                from_account or None, from_bank or None, from_bank_name or None,
                from_holder or None, memo,
            )
    log.info("interbank_deposit", to_account=account_no, amount=amount,
             from_bank=from_bank, tran_id=body.get("tran_id"))
    return {"ok": True, "holder_name": row["ACCOUNT_HOLDER_NAME"]}
