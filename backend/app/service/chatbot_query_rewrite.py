"""챗봇 쿼리 재작성 — 임베딩 전에 질문을 검색 친화형으로 정제.

배경 (rag-lab 실험 4): 사용자 원문을 그대로 임베딩하면 음차("디에스알")·구어·이모지·
오타가 검색을 흔든다. `AI_LLM_CALL_LOG.REWRITTEN_QUERY` 가 항상 NULL 이던 자리를 채운다.

두 단계:
  1. normalize_query  — 규칙 기반(음차 사전 + 구어/이모지 정리). 싸고 빠르고 결정적.
                        모든 경로에 항상 적용해도 부담 없음.
  2. llm_rewrite_query — LLM 으로 도메인 용어 정렬·핵심 명사화. 강력하지만 +1 LLM 호출.
                        비용/지연 때문에 선택 적용(예: VECTOR tier 또는 1차 검색 약할 때).
"""

from __future__ import annotations

import re

# 한국어 음차 → 표준 약어 (코퍼스에 약어로 적혀 있어 음차로는 매칭이 흔들림)
_TRANSLIT = {
    "디에스알": "DSR",
    "디티아이": "DTI",
    "엘티브이": "LTV",
    "오티피": "OTP",
    "에이티엠": "ATM",
    "에프엑스": "FX",
    "케이와이씨": "KYC",
    "씨비오": "CBO",
    "에이엠엘": "AML",
}
_TRANSLIT_RE = re.compile("|".join(map(re.escape, _TRANSLIT)))

# 의미 없는 구어 자모 반복 (ㅠㅠ, ㅋㅋ, ㅎㅎ, ㅜㅜ)
_JAMO_NOISE = re.compile(r"[ㅋㅎㅠㅜ]{2,}|[ㅋㅎㅠㅜ](?=\s|$)")
# 반복 문장부호
_PUNCT_RUN = re.compile(r"([?!.…])\1+")
_WS = re.compile(r"\s+")


def normalize_query(message: str) -> str:
    """규칙 기반 정제 — 음차 표준화 + 구어 노이즈 제거. 결정적·무비용."""
    if not message:
        return ""
    s = _TRANSLIT_RE.sub(lambda m: _TRANSLIT[m.group(0)], message)
    s = _JAMO_NOISE.sub(" ", s)
    s = _PUNCT_RUN.sub(r"\1", s)
    s = _WS.sub(" ", s).strip()
    return s or message


_REWRITE_SYSTEM = (
    "너는 은행 고객 질문을 내부 약관·FAQ 검색에 적합한 한국어 질의로 바꾸는 도구다. "
    "구어체·감탄사·이모지를 빼고, 약어는 표준형으로(예: 디에스알→DSR), 핵심 명사 위주로 "
    "다시 쓴다. 의미를 바꾸거나 새 정보를 추가하지 마라. 한 줄, 질의문만 출력. 설명 금지."
)


async def llm_rewrite_query(message: str) -> str:
    """LLM 으로 검색 친화 질의 재작성. 실패 시 normalize_query 폴백."""
    base = normalize_query(message)
    if not base:
        return base
    try:
        from .llm import chat_completion

        out = await chat_completion(_REWRITE_SYSTEM, base, max_tokens=64, agent_id="query_rewrite")
        if out:
            line = out.strip().splitlines()[0].strip().strip('"').strip()
            # LLM 이 너무 짧게/길게 내거나 빈 줄이면 규칙 정제본 사용
            if 2 <= len(line) <= 120:
                return line
    except Exception:
        pass
    return base
