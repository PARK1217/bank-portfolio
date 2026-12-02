"""원/달러 환율 — 한국은행 ECOS 「주요국 통화의 대원화환율」(731Y001, 일별, 0000001 원/미국달러 매매기준율).

- 하루 한 번만 받아 AI_FX_RATE 에 저장(기준일·환율·출처), 화면은 저장값을 쓴다.
- 최근 10일 범위로 조회해 마지막 행을 쓴다(주말·공휴일은 행이 없음). TIME = 환율 기준일.
- 실패하면 마지막 저장값 → USD_KRW_RATE(.env 고정값) → None(화면은 달러만) 순서로 대체.
- 키가 URL 경로에 들어가므로 httpx(OpenTelemetry 가 URL 을 span 에 남김)가 아니라 urllib 로 부르고,
  URL·키는 로그에 남기지 않는다.
"""

from __future__ import annotations

import asyncio
import json
import urllib.request
from datetime import date, timedelta
from decimal import Decimal

import structlog

from ..config import settings

log = structlog.get_logger("fx_rate")

SOURCE = "ECOS 731Y001/0000001"
_URL = "https://ecos.bok.or.kr/api/StatisticSearch/{key}/json/kr/1/20/731Y001/D/{start}/{end}/0000001"
_mem: dict = {"checked": None, "value": None}  # 하루 한 번만 ECOS 를 시도


def _fetch_ecos_sync(today: date) -> tuple[str, Decimal] | None:
    url = _URL.format(key=settings.ECOS_API_KEY, start=(today - timedelta(days=10)).strftime("%Y%m%d"),
                      end=today.strftime("%Y%m%d"))
    with urllib.request.urlopen(url, timeout=15) as r:  # noqa: S310 — 고정 호스트
        data = json.loads(r.read().decode("utf-8"))
    rows = ((data.get("StatisticSearch") or {}).get("row")) or []
    if not rows:
        return None
    last = rows[-1]
    return str(last["TIME"]), Decimal(str(last["DATA_VALUE"]).replace(",", ""))


async def _latest_saved(conn) -> dict | None:
    r = await conn.fetchrow('SELECT "RATE_DATE", "USD_KRW", "SOURCE", "FETCHED_AT" FROM public."AI_FX_RATE" '
                            'ORDER BY "RATE_DATE" DESC LIMIT 1')
    return {"rate": float(r["USD_KRW"]), "date": r["RATE_DATE"], "source": r["SOURCE"],
            "fetched_at": r["FETCHED_AT"]} if r else None


async def usd_krw(pool) -> dict | None:
    """{"rate", "date", "source"} 또는 None(달러로만 표시). 하루 한 번만 ECOS 를 부른다."""
    today = date.today()
    saved = None
    try:
        async with pool.acquire() as conn:
            saved = await _latest_saved(conn)
            fetched_today = saved and saved["fetched_at"] and saved["fetched_at"].date() == today
            if settings.ECOS_API_KEY and not fetched_today and _mem["checked"] != today:
                _mem["checked"] = today
                try:
                    got = await asyncio.to_thread(_fetch_ecos_sync, today)
                except Exception as e:
                    log.warning("ecos_fetch_failed", error=type(e).__name__)  # URL(키 포함)은 남기지 않음
                    got = None
                if got:
                    await conn.execute(
                        'INSERT INTO public."AI_FX_RATE" ("RATE_DATE", "USD_KRW", "SOURCE", "FETCHED_AT") '
                        'VALUES ($1, $2, $3, now()) ON CONFLICT ("RATE_DATE") DO UPDATE SET '
                        '"USD_KRW" = EXCLUDED."USD_KRW", "FETCHED_AT" = now()', got[0], got[1], SOURCE)
                    saved = await _latest_saved(conn)
                    log.info("ecos_rate_saved", rate_date=got[0], usd_krw=str(got[1]))
    except Exception:
        log.exception("fx_rate_read_failed")  # 테이블 없음(db/31 미적용) 등 → 아래 대체
    if saved:
        return {"rate": saved["rate"], "date": saved["date"], "source": saved["source"]}
    if settings.USD_KRW_RATE:
        return {"rate": float(settings.USD_KRW_RATE), "date": None, "source": "USD_KRW_RATE(.env 고정값)"}
    return None
