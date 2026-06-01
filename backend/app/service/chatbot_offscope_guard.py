"""챗봇 업무 범위 밖(off-scope) 거절 가드 — 코드 휴리스틱.

배경 (rag-lab 실험 3): OOD 질문 중 "코인·주식 추천", "다른 은행 금리 비교" 류는
은행 도메인과 의미가 가까워(코사인 거리 0.35~0.58) 거리 임계값(0.70)으로는 거절되지
않는다. 거리(의미)가 아니라 의도(키워드)로 잡아야 한다. authz·multi_topic 가드와 같은
자리(RAG 라우팅 앞단)에서 정적 거절로 단락.

USER 전용. ADMIN(직원 SOP)은 가상자산 AML·투자 컴플라이언스 등이 정상 업무일 수 있어
가드하지 않는다(위양성 위험).

탐지(보수적):
  - 암호화폐: 코인/비트코인/이더리움/가상화폐/암호화폐/알트코인/도지 → 단독 발동
  - 투자종목: 주식/종목/증권/매수/매도/선물/옵션/ETF/펀드추천 → 단독 발동
  - 타행 비교: (다른 은행|타 은행|경쟁사) + (금리|이율|우대|비교|어디|좋|싸|낫|추천|많)
    → "타행 이체/송금"(우리 서비스)와 구분 위해 '다른 은행' 계열만, 비교 의도어와 AND
"""

from __future__ import annotations

import re

# 암호화폐 — 본 은행 업무 아님 (단독 발동)
_CRYPTO_PAT = re.compile(
    r"(비트\s*코인|비트코인|이더\s*리움|이더리움|가상\s*화폐|암호\s*화폐|"
    r"알트\s*코인|도지\s*코인|리플|코인\s*(?:추천|사|살|투자|시세))"
)

# 주식·투자종목 — 예적금/대출이 아닌 투자상품 (단독 발동)
_STOCK_PAT = re.compile(
    r"(주식|종목|증권|상장\s*기업|매수|매도|공모주|선물\s*거래|옵션\s*거래|"
    r"ETF|펀드\s*추천|어떤\s*펀드)"
)

# 타행·경쟁사 지칭
_OTHER_BANK_PAT = re.compile(r"(다른\s*은행|타\s*은행|타은행|경쟁\s*(?:사|은행)|다른\s*금융\s*사)")
# 비교·추천 의도 (타행과 AND 로만 발동 — '타행 이체' 정상 질문 보호)
_COMPARE_PAT = re.compile(r"(금리|이율|우대|비교|어디|어느|좋|싸|낫|추천|많|유리)")

USER_REFUSAL = (
    "투자 종목·암호화폐 추천이나 다른 금융사 상품 비교는 도와드릴 수 없어요. "
    "다온뱅크의 예적금·대출·이체·카드 관련 질문을 도와드릴게요. "
    "투자 상담이 필요하시면 영업점이나 상담원(1588-0000)을 이용해 주세요."
)


def detect_offscope(message: str, audience: str = "USER") -> str | None:
    """업무 범위 밖 질문이면 거절 응답 문자열, 아니면 None. USER 전용."""
    if not message or (audience or "USER").upper() == "ADMIN":
        return None
    if _CRYPTO_PAT.search(message):
        return USER_REFUSAL
    if _STOCK_PAT.search(message):
        return USER_REFUSAL
    if _OTHER_BANK_PAT.search(message) and _COMPARE_PAT.search(message):
        return USER_REFUSAL
    return None
