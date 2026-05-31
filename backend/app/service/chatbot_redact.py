"""고객(USER) 챗봇 응답에서 내부 화면·프로세스 식별자 제거.

시드 FAQ / 약관 일부에 'SCR-OP-005' 같은 내부 설계 코드가 박혀있다.
직원(ADMIN) 챗봇은 봐도 무방하지만 USER 챗봇 응답엔 노출되면 안 됨.
응답 시점에 정규식으로 정리 — 시드 일괄 재작성/재색인보다 안전·즉시 적용.

대상 패턴
  SCR-XX-NNN  → 화면 식별자 (가이드 시트 SCR 시리즈)
  + 그 코드가 들어있던 빈 괄호 '()' 자동 정리
  + 결과 다중 공백 collapse

USER endpoint(send/history/source) 응답 직전에 적용. ADMIN endpoint 는
무관 — 모듈 import 안 됨.
"""

from __future__ import annotations

import re
from typing import Any


_SCR_CODE_RE = re.compile(r"SCR-[A-Z0-9]+-\d+")
_EMPTY_PAREN_RE = re.compile(r"[\(（][\s,~·\-\.]*[\)）]")
_MULTI_SPACE_RE = re.compile(r"  +")


def redact_for_user(text: str | None) -> str | None:
    """None / 빈 문자열은 그대로. 그 외엔 내부 코드 + 빈 괄호 + 다중 공백 정리."""
    if not text:
        return text
    out = _SCR_CODE_RE.sub("", text)
    out = _EMPTY_PAREN_RE.sub("", out)
    out = _MULTI_SPACE_RE.sub(" ", out)
    return out.strip()


def redact_assistant_message(msg: dict[str, Any] | None) -> None:
    """ASSISTANT 메시지 dict in-place 정리 — content + sources.{title,snippet}."""
    if not msg:
        return
    msg["content"] = redact_for_user(msg.get("content"))
    for s in (msg.get("sources") or []):
        s["title"] = redact_for_user(s.get("title"))
        s["snippet"] = redact_for_user(s.get("snippet"))


def redact_source_detail(src: dict[str, Any] | None) -> None:
    """출처 상세 dict in-place 정리 — title + clauses.body."""
    if not src:
        return
    src["title"] = redact_for_user(src.get("title"))
    for c in (src.get("clauses") or []):
        c["body"] = redact_for_user(c.get("body"))
        # clause 식별자(예: '제3조') 는 사용자에게도 유효한 정보라 보존
