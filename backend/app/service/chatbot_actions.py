"""챗봇 답변에 부착할 액션 버튼 매핑 (deterministic, LLM 호출 없음).

KEYWORD/FAQ tier 매칭 응답에 카테고리·질문 키워드 기반으로 1~4개 버튼을 부착해
사용자가 답변 → 다음 화면으로 한 번에 이동하게 한다.

설계
  - 카테고리(AI_FAQ.CATEGORY) 가 1차 분기. 같은 카테고리 안에서 키워드(FDS/OTP/비번)
    로 sub-route 결정.
  - 답변 본문에서 '(NNN)' 패턴(3자리 상품 ID)을 추출 → /products/{id} secondary 액션
    자동 추가. PRODUCT 테이블 추가 lookup 안 함 — 존재하지 않는 ID 는 라우트 페이지가
    처리. (시드 카탈로그 ID 201·202·305·406·407 등이 답변에 자주 박혀있음)
  - VECTOR tier (약관/SOP) 는 출처 다양해서 액션 매핑이 부정확 → 액션 0개 반환.

반환: list[dict]. dict 형태 = {"label": str, "href": str, "kind": "primary"|"secondary"}.
프론트는 이 그대로 버튼으로 렌더.
"""

from __future__ import annotations

import re


_PRODUCT_ID_RE = re.compile(r"[\(（]\s*([0-9]{3})\s*[\)）]")


def _has_any(text: str, *needles: str) -> bool:
    return any(n in text for n in needles)


def _extract_product_ids(answer: str | None) -> list[str]:
    if not answer:
        return []
    # 등장 순서 보존 + 중복 제거
    seen: set[str] = set()
    out: list[str] = []
    for pid in _PRODUCT_ID_RE.findall(answer):
        if pid not in seen:
            seen.add(pid)
            out.append(pid)
    return out


def actions_for(
    *,
    category: str | None,
    question: str | None,
    answer: str | None,
    audience: str = "USER",
) -> list[dict]:
    """카테고리 + 질문/답변 키워드 기반 액션 리스트. 최대 4개. 없으면 빈 리스트.

    Frontend `ChatActions` 가 그대로 받아 Link 버튼으로 렌더.

    audience 가드: 본 매핑은 USER 사이드(3001) 경로 전용. ADMIN(5001) 콘솔에는
    /security/* /transfer/* /signup 등 대응 경로가 없어 잘못 부착 시 404. 현재
    chat_send 는 ADMIN 일 때 force_llm 분기로 FAQ/KEYWORD tier 를 건너뛰어 이 함수가
    호출되지 않지만, 회귀로 누수 위험 방지차 ADMIN 호출 시 빈 리스트 명시 반환.
    """
    if (audience or "USER").upper() == "ADMIN":
        return []
    cat = (category or "").upper()
    q_a = f"{question or ''} {answer or ''}"
    out: list[dict] = []

    if cat == "SECURITY":
        if _has_any(q_a, "FDS", "이상감지", "이상거래", "의심거래", "보이스피싱", "피싱", "사기"):
            out.append({"label": "FDS 알림함 열기", "href": "/security/fds-alerts", "kind": "primary"})
            out.append({"label": "최근 거래 내역", "href": "/accounts", "kind": "secondary"})
        elif "OTP" in q_a:
            out.append({"label": "OTP 설정", "href": "/security/otp", "kind": "primary"})
        elif _has_any(q_a, "비밀번호", "비번", "잠겼", "잠금"):
            out.append({"label": "비밀번호 변경", "href": "/security/password", "kind": "primary"})
        else:
            out.append({"label": "보안 설정", "href": "/security", "kind": "primary"})

    elif cat == "PRODUCT":
        out.append({"label": "상품 카탈로그", "href": "/products", "kind": "primary"})
        for pid in _extract_product_ids(answer):
            out.append({"label": f"상품 {pid} 자세히", "href": f"/products/{pid}", "kind": "secondary"})

    elif cat == "TRANSFER":
        out.append({"label": "이체하기", "href": "/transfer", "kind": "primary"})
        if _has_any(q_a, "한도"):
            out.append({"label": "이체 한도 변경", "href": "/security/transfer-limit", "kind": "secondary"})

    elif cat == "AUTO_TRANSFER":
        out.append({"label": "자동이체 관리", "href": "/transfer/auto", "kind": "primary"})

    elif cat == "LOAN":
        out.append({"label": "대출 상품 보기", "href": "/loans", "kind": "primary"})

    elif cat == "ACCOUNT":
        out.append({"label": "내 계좌", "href": "/accounts", "kind": "primary"})

    elif cat == "SIGNUP":
        out.append({"label": "회원가입 시작", "href": "/signup", "kind": "primary"})

    return out[:4]
