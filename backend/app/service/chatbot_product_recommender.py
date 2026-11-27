"""상품 추천 의도 검출 + PRODUCT 테이블 동적 응답 합성.

KEYWORD/FAQ tier 라우팅 앞단에서 사용자가 '○○ 추천' 류 의도를 보이면 RAG 우회하고
PRODUCT 테이블 직접 조회 + template 답변 + 각 상품 deep link actions 생성.
LLM 호출 없음, deterministic.

trigger (false positive 최소화 위해 보수적 — 둘 다 AND)
  - 상품 타입 키워드 1개 이상 (INSTALL/DEPOSIT/LOAN/FOREIGN/SAVING)
  - 추천 마커 1개 이상 ("추천"·"좋은거"·"어떤거"·"뭐가 좋"·"보여줘"…)

예시
  "적금 추천해줘"         → INSTALL  → 적금 6종 + 각 상품 deep link
  "정기예금 좋은거"         → DEPOSIT  → 정기예금 N종
  "외화 상품 보여줘"        → FOREIGN  → 외화 상품 + deep link
  "적금 자동납입 등록"      → None    → RAG 정상 동작
  "정기예금이 뭐예요?"      → None    → RAG 정상 동작
"""

from __future__ import annotations

from contextlib import nullcontext

from ..db import get_pool


# 우선순위 — 구체적인 것부터 (정기예금 매칭 먼저, 예금 단독은 폴백)
_PRODUCT_TYPE_KEYWORDS: list[tuple[str, list[str]]] = [
    ("DEPOSIT",  ["정기예금"]),
    ("INSTALL",  ["적금", "정기적금"]),
    ("LOAN",     ["대출", "신용대출", "마이너스통장"]),
    ("FOREIGN",  ["외화", "외환"]),
    ("SAVING",   ["자유입출금", "보통예금"]),
    ("DEPOSIT",  ["예금"]),  # "예금" 단독 폴백
]

_RECOMMEND_MARKERS: tuple[str, ...] = (
    "추천", "좋은거", "좋은 거", "좋은건", "어떤거", "어떤 거", "어떤게",
    "뭐가 좋", "뭐 좋", "골라", "보여줘", "보여줄래", "알려줘",
)

_TYPE_LABEL: dict[str, str] = {
    "DEPOSIT": "정기예금",
    "INSTALL": "적금",
    "LOAN":    "대출",
    "FOREIGN": "외화/외환",
    "SAVING":  "자유입출금/보통예금",
}


def detect_product_intent(message: str) -> str | None:
    """상품 추천 의도면 PRODUCT_TYPE_CD 반환, 아니면 None."""
    if not message or len(message.strip()) < 4:
        return None
    if not any(m in message for m in _RECOMMEND_MARKERS):
        return None
    for ptype, kws in _PRODUCT_TYPE_KEYWORDS:
        if any(kw in message for kw in kws):
            return ptype
    return None


async def fetch_products(product_type: str, limit: int = 10, conn=None) -> list[dict]:
    # conn: 에이전트 도구가 넘기는 읽기 전용 연결. 없으면 지금처럼 풀에서 빌림.
    async with (get_pool().acquire() if conn is None else nullcontext(conn)) as conn:
        rows = await conn.fetch(
            'SELECT "PRODUCT_ID", "PRODUCT_NAME" '
            'FROM public."PRODUCT" '
            'WHERE "PRODUCT_TYPE_CD" = $1 '
            "  AND (\"DELETE_YN\" IS NULL OR \"DELETE_YN\" = 'N') "
            "  AND \"PRODUCT_STATUS_CD\" IN ('SALE','ACTIVE') "
            'ORDER BY "PRODUCT_ID" '
            'LIMIT $2',
            product_type, int(limit),
        )
    return [
        {"product_id": int(r["PRODUCT_ID"]), "product_name": r["PRODUCT_NAME"]}
        for r in rows
    ]


def build_recommendation(product_type: str, products: list[dict]) -> tuple[str, list[dict]]:
    """답변 텍스트 + 액션 리스트. 답변엔 상품명·ID 나열, 액션은 각 상품 deep link."""
    label = _TYPE_LABEL.get(product_type, "상품")
    if not products:
        text = (
            f"현재 안내드릴 {label} 상품이 없습니다. "
            "상담원 연결 또는 영업점에서 확인해 주세요."
        )
        return text, []

    lines = [f"{label} 상품 {len(products)}가지를 안내해 드려요."]
    for p in products:
        lines.append(f"- {p['product_name']} ({int(p['product_id']):03d})")
    lines.append("")
    lines.append("아래 [상품 ○○○] 버튼으로 각 상품 상세 페이지로 바로 이동하실 수 있습니다.")
    text = "\n".join(lines)

    actions: list[dict] = [
        {"label": "전체 상품 카탈로그", "href": "/products", "kind": "primary"}
    ]
    for p in products[:6]:  # 액션 6개 제한 — 더 보려면 카탈로그
        pid = int(p["product_id"])
        actions.append({
            "label": f"{p['product_name']} ({pid:03d})",
            "href": f"/products/{pid}",
            "kind": "secondary",
        })
    return text, actions
