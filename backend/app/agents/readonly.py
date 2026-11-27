"""도구 전용 읽기 전용 DB 연결.

두 겹으로 막는다.
  1. PG: `conn.transaction(readonly=True)` — 트랜잭션 안의 INSERT/UPDATE/DELETE 를 서버가 ReadOnlySqlTransaction 으로 거절.
  2. 코드: fetch / fetchrow / fetchval 만 열어 둔 래퍼. SELECT·WITH 로 시작하지 않는 SQL 은 보내기 전에 거절.
     execute / executemany / copy 같은 쓰기 경로는 아예 없다.
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager

from ..db import get_pool

_READ_SQL = re.compile(r"^\s*\(?\s*(SELECT|WITH)\b", re.IGNORECASE)
_WRITE_WORDS = re.compile(r"\b(INSERT|UPDATE|DELETE|MERGE|TRUNCATE|DROP|ALTER|CREATE|GRANT|COPY)\b", re.IGNORECASE)


class ReadOnlyViolation(PermissionError):
    pass


def _check(sql: str) -> None:
    if not _READ_SQL.match(sql or ""):
        raise ReadOnlyViolation("도구는 SELECT/WITH 만 실행할 수 있습니다")
    # WITH … INSERT 같은 쓰기 CTE 도 막는다 (문자열 안 단어는 오탐이 될 수 있어 따옴표 밖만 본다)
    unquoted = re.sub(r"'[^']*'|\"[^\"]*\"", "", sql)
    if _WRITE_WORDS.search(unquoted):
        raise ReadOnlyViolation("도구 SQL 에 쓰기 문장이 있습니다")


class ReadOnlyConn:
    def __init__(self, conn) -> None:
        self._conn = conn

    async def fetch(self, sql: str, *args):
        _check(sql)
        return await self._conn.fetch(sql, *args)

    async def fetchrow(self, sql: str, *args):
        _check(sql)
        return await self._conn.fetchrow(sql, *args)

    async def fetchval(self, sql: str, *args):
        _check(sql)
        return await self._conn.fetchval(sql, *args)


@asynccontextmanager
async def readonly_conn():
    async with get_pool().acquire() as conn:
        async with conn.transaction(readonly=True):
            yield ReadOnlyConn(conn)
