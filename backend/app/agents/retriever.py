"""pgvector 검색을 LangChain 리트리버로 감쌈 — 검색 로직·SQL 은 전환 전 chat_send 그대로.

- 쿼리 임베딩: app/service/chatbot.py 의 `_embed_query` (로컬 jhgan/ko-sroberta-multitask, 정규화).
- SQL: AI_FAQ `<=>` 코사인 거리 top-k, audience 필터(USER → USER·BOTH / ADMIN → USER·ADMIN·BOTH),
  ADMIN 이면 SYNTH_SOP 거리 -0.15 가산점 — 모두 그대로.
- 읽기 전용 연결(readonly_conn)로만 조회.
- Document.page_content = ANSWER, metadata = 행 전체(FAQ_ID·CATEGORY·QUESTION·ANSWER·AUDIENCE_CD·SOURCE_TAG·distance).
"""

from __future__ import annotations

from langchain_core.callbacks import AsyncCallbackManagerForRetrieverRun, CallbackManagerForRetrieverRun
from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever

from .readonly import readonly_conn

SEARCH_SQL = (
    'SELECT "FAQ_ID", "CATEGORY", "QUESTION", "ANSWER", "AUDIENCE_CD", "SOURCE_TAG", '
    '       ("EMBEDDING" <=> $1::vector) - '
    '       (CASE WHEN "SOURCE_TAG" = \'SYNTH_SOP\' THEN 0.15 ELSE 0.0 END) '
    '       AS distance '
    'FROM public."AI_FAQ" '
    'WHERE "STATUS_CD" = \'ACTIVE\' '
    '  AND ("DELETE_YN" IS NULL OR "DELETE_YN" = \'N\') '
    '  AND "AUDIENCE_CD" = ANY($2::text[]) '
    'ORDER BY distance LIMIT {k}'
)


def audience_filter(audience: str) -> list[str]:
    return ["USER", "BOTH"] if (audience or "USER").upper() != "ADMIN" else ["USER", "ADMIN", "BOTH"]


class PgVectorFaqRetriever(BaseRetriever):
    audience: str = "USER"
    k: int = 5

    def _get_relevant_documents(self, query: str, *, run_manager: CallbackManagerForRetrieverRun) -> list[Document]:
        raise NotImplementedError("asyncpg 전용 — ainvoke 를 쓴다")

    async def _aget_relevant_documents(
        self, query: str, *, run_manager: AsyncCallbackManagerForRetrieverRun
    ) -> list[Document]:
        from ..service.chatbot import _embed_query  # 모델 싱글턴은 chatbot 모듈에 그대로 둔다

        vec = _embed_query(query)
        async with readonly_conn() as conn:
            rows = await conn.fetch(SEARCH_SQL.format(k=int(self.k)), vec, audience_filter(self.audience))
        return [Document(page_content=r["ANSWER"] or "", metadata=dict(r)) for r in rows]
