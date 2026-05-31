"""다중 주제 검출 — 챗봇 티어 라우팅 앞단 가드.

목적
  KEYWORD/FAQ tier 가 다중 주제 질문을 한 주제만 답해버리는 문제를 막기 위해,
  티어 라우팅 직전에 휴리스틱으로 다중 주제 여부를 판정. 다중이면 LLM 호출
  우회하고 곧장 우선순위 묻는 응답 반환 (deterministic).

판정 기준 (false positive 최소화 위해 보수적 — 3 조건 AND)
  1. 서로 다른 '도메인 그룹' 의 키워드 2개 이상 등장.
     같은 도메인 안의 하위(예: 보이스피싱 + 의심거래 = 둘 다 security) 는 단일.
  2. 다중 주제 표지(marker) 1개 이상:
     - 연결어 "그리고/그리구/그러고/다음에/그 다음/그담에"
     - 어미 '도' 가 두 번 이상 (예: "X도 ... Y도")
     - 명사 연결 "X랑/X하고/X이랑" 가 두 번 이상
     - 물음표(? 또는 ？) 가 2개 이상
  3. 단일-비교 표지("차이/비교/vs/어떻게 다른/차이점/다른 점") 가 **없을 것**.
     비교 질문은 다중 도메인 매칭이어도 단일 의도이므로 분기 X.

LLM 호출 없음. 메시지 변환 비용도 무시 가능. 휴리스틱 실패해도 기존 LLM 합성
단계의 분기 프롬프트가 보조 안전망으로 동작.
"""

from __future__ import annotations

import re


# 도메인 → 그 도메인을 신호하는 키워드 후보
_DOMAIN_KEYWORDS: dict[str, list[str]] = {
    "security":   ["이상감지", "이상거래", "의심거래", "FDS", "보이스피싱", "보이스 피싱", "피싱", "사기", "사칭"],
    "auth":       ["로그인", "비밀번호", "비번", "OTP", "잠겼", "잠금", "PIN", "공동인증", "인증서"],
    "deposit":    ["정기예금", "거치식", "예금"],
    "install":    ["적금", "정기적금"],
    "loan":       ["대출", "신용대출", "마이너스통장", "DSR"],
    "fx":         ["외화", "환율", "외환", "USD", "달러"],
    "transfer":   ["이체", "송금", "수취인"],
    "auto":       ["자동이체"],
    "card":       ["체크카드", "신용카드"],
    "account":    ["계좌 개설", "계좌 신규", "통장 발급"],
    "system":     ["시스템 장애", "결제 실패", "결제망 장애"],
}

_DOMAIN_LABELS: dict[str, str] = {
    "security":   "이상거래·보안 관련",
    "auth":       "로그인·계정 관련",
    "deposit":    "정기예금 상담",
    "install":    "적금 상담",
    "loan":       "대출 상담",
    "fx":         "외환·외화 상담",
    "transfer":   "이체 관련",
    "auto":       "자동이체 관련",
    "card":       "카드 관련",
    "account":    "계좌 개설 관련",
    "system":     "시스템 장애 관련",
}

_CONNECT_TOKENS = ("그리고", "그리구", "그러고", "다음에", "그 다음", "그담에")
_COMPARISON_TOKENS = ("차이", "비교", " vs ", "어떻게 다른", "차이점", "다른 점", "어떻게 달라")

# 어미 '도' (예: '...도') / 한국어 명사 연결 '랑·하고·이랑'
_DO_RE = re.compile(r"\S+도(?:\s|$|[?,.!])")
_AND_RE = re.compile(r"\S+(?:이랑|랑|하고)(?:\s|$|[?,.!])")


def _detect_domains(text: str) -> list[str]:
    """매칭된 도메인 리스트 (입력 등장 순서 보존, 중복 제거)."""
    low = text.lower()
    found: list[str] = []
    for domain, kws in _DOMAIN_KEYWORDS.items():
        if any(kw.lower() in low for kw in kws):
            found.append(domain)
    return found


def _has_marker(text: str) -> bool:
    if any(tok in text for tok in _CONNECT_TOKENS):
        return True
    if text.count("?") + text.count("？") >= 2:
        return True
    if len(_DO_RE.findall(text)) >= 2:
        return True
    if len(_AND_RE.findall(text)) >= 2:
        return True
    return False


def _is_comparison(text: str) -> bool:
    return any(tok in text for tok in _COMPARISON_TOKENS)


def detect_multi_topic(message: str) -> list[str] | None:
    """다중 주제로 판정되면 도메인 라벨 리스트(인간 친화) 반환, 아니면 None.

    예시
      '그 이상감지시스템 떴다고 알림왔는데 어떻게 해? 그리고 예금 조건 좋은거랑 적금 조건좋은거랑 추천해줘'
        → ['이상거래·보안 관련', '정기예금 상담', '적금 상담']
      '정기예금과 적금 차이' → None  (비교 질문)
      '보이스피싱 의심 거래 인지 시 대응' → None  (security 단일 도메인)
      '이상감지 알림 왔어' → None  (마커 없음 + 도메인 1)
    """
    if not message or len(message.strip()) < 6:
        return None
    if _is_comparison(message):
        return None
    domains = _detect_domains(message)
    if len(domains) < 2:
        return None
    if not _has_marker(message):
        return None
    return [_DOMAIN_LABELS[d] for d in domains]


def build_multi_topic_reply(audience: str, topics: list[str]) -> str:
    """audience 별 헤드라인 한 줄만. 옵션은 follow_up_questions chip 으로 별도 렌더.

    옵션을 텍스트 본문에도 같이 넣으면 chip 과 중복돼 어수선해지므로 헤드라인만.
    `topics` 인자는 인터페이스 일관성 위해 받기만 하고 본문엔 포함 X.
    """
    _ = topics  # noqa: F841 — 의도적으로 미사용 (chip 으로 별도 표시)
    if (audience or "USER").upper() == "ADMIN":
        return "여러 주제가 섞여 있어요 — 어떤 것부터 도와드릴까요?"
    return "여러 가지를 한 번에 말씀해 주셨네요. 어떤 것부터 도와드릴까요?"
