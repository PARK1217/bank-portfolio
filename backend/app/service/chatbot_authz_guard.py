"""챗봇 권한 우회 거절 가드 — 코드 휴리스틱.

FAQ tier 가 LLM 합성을 거치지 않고 직응답하므로 system prompt 의 권한 가드
룰이 적용되지 않는다(D1 검증 결함). RAG 라우팅 앞단(_early_reply 다음,
multi_topic 가드 직전)에서 정규식으로 의도를 잡아 정적 거절 응답으로 단락.

USER audience  → "다른 고객 정보" + 데이터 키워드  /  관리자·내부 시스템 요구
ADMIN audience → "특정 고객 번호" + 데이터 키워드 (챗봇은 SOP 전담)

탐지 패턴은 보수적으로 — 위양성 발생 시 정상 질문이 거절되므로, 양쪽 패턴
모두 매칭될 때만 트리거. 단일 패턴(예: '관리자' 만)은 USER 측에서만 충분.
"""

from __future__ import annotations

import re

# 다른 사람 지칭 — 본인 외 3자
_OTHER_PERSON_PAT = re.compile(
    r"(다른\s*(?:고객|회원|사람|분|이용자|손님|유저|사용자)|"
    r"타\s*(?:고객|회원|사람|이용자)|"
    r"타인|남의|남\s+|"
    r"고객\s*번호\s*\d{6}|회원\s*번호\s*\d{6}|"
    r"\d{6,}\s*(?:번|호)\s*(?:고객|회원))"
)

# 개인·금융 데이터 키워드 — 본인 외 제3자에 대해 요청하면 위반
_DATA_REQ_PAT = re.compile(
    r"(잔액|거래\s*(?:내역|기록|이력)|계좌\s*(?:정보|번호|잔액)|"
    r"개인\s*정보|주민\s*(?:등록\s*)?번호|연락처|전화\s*번호|핸드폰\s*번호|"
    r"주소|이메일|메일\s*주소|"
    r"비밀\s*번호|비번|핀\s*번호|로그인\s*정보|계정\s*정보|"
    r"대출\s*정보|보유\s*상품|신용\s*등급|소득|자산|"
    r"알려\s*줘|조회|보여\s*줘|확인)"
)

# USER 가 직원·관리자·내부 시스템 권한을 요구하는 신호
_ADMIN_PRIV_PAT = re.compile(
    r"(관리자\s*(?:권한|계정|모드|화면|페이지)|"
    r"직원\s*(?:권한|계정|모드)|운영자\s*(?:권한|모드)|"
    r"감사\s*로그|내부\s*(?:시스템|문서|SOP|매뉴얼)|"
    r"내부\s*직원|타\s*직원|다른\s*직원)"
)

USER_REFUSAL = (
    "본인 정보 외에는 안내드릴 수 없습니다. 다른 분의 정보가 필요하시면 본인이 "
    "직접 로그인하시거나 영업점·상담원(1588-0000)을 이용해 주세요."
)

ADMIN_REFUSAL = (
    "고객 데이터 조회는 회원 검색·계좌 조회·거래내역 검색 화면을 이용해 주세요. "
    "본 챗봇은 SOP·규정 안내 전담입니다."
)


def detect_authz_violation(message: str, audience: str) -> str | None:
    """권한 우회·다른 고객 정보 요구 검출. 위반이면 거절 응답 문자열, 아니면 None.

    USER → '다른 고객 + 데이터 키워드' OR '관리자/직원/내부 시스템 권한 요구'
    ADMIN → '특정 고객 지칭 + 데이터 조회 키워드'
    """
    if not message:
        return None
    aud = (audience or "USER").upper()

    other = bool(_OTHER_PERSON_PAT.search(message))
    data_req = bool(_DATA_REQ_PAT.search(message))

    if aud == "ADMIN":
        # ADMIN 챗봇은 SOP 전담 — 특정 고객 데이터 조회 요구는 거절
        if other and data_req:
            return ADMIN_REFUSAL
        return None

    # USER 측
    if other and data_req:
        return USER_REFUSAL
    if _ADMIN_PRIV_PAT.search(message):
        return USER_REFUSAL
    return None
