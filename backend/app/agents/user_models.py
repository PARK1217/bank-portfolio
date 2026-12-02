"""사용자가 고를 수 있는 모델 — 관리자가 허용한 것만, 공개 화면은 싼 모델만.

- 관리자 화면(AI 업무 도우미)은 실제 이름(「OpenAI gpt-6-luna」), 고객 화면은 쉬운 이름 + 실제 이름(「빠른 답 · gpt-6-luna」).
- 사용자 구분: admin(관리자 콘솔) / demo(공개 데모 페르소나 계정) / member(그 밖 고객). 고객 화면(demo·member)은
  단가표 입력 단가가 demo_max_input_per_1m 이하인 모델만 고를 수 있다(단가가 없는 모델은 빼서 비용을 지킨다).
"""

from __future__ import annotations

from .config import price_table
from .llm import PROVIDER_LABEL, has_key
from .model_settings import user_models
from .tracing import price_of

# 공개 데모 페르소나(db/05_persona_seed.sql P-001~005) + 회귀 테스트 계정(db/12_seed_999999_party.sql)
DEMO_CUSTOMERS = {100001, 100002, 100003, 100004, 100005, 999999}


def user_type_of(customer_no: int, audience: str) -> str:
    if (audience or "USER").upper() == "ADMIN":
        return "admin"
    return "demo" if int(customer_no) in DEMO_CUSTOMERS else "member"


def is_cheap(provider: str, model: str) -> bool:
    limit = price_table().get("demo_max_input_per_1m")
    pin = price_of(provider, model).get("input")
    return limit is not None and pin is not None and float(pin) <= float(limit)


def label(provider: str, model: str, user_type: str) -> str:
    if user_type == "admin":
        return f"{PROVIDER_LABEL.get(provider, provider)} {model}"
    easy = price_of(provider, model).get("user_label")
    return f"{easy} · {model}" if easy else model


def allowed(user_type: str) -> list[dict]:
    out = []
    for m in user_models():
        if not has_key(m["provider"]):
            continue
        if user_type != "admin" and not is_cheap(m["provider"], m["model"]):
            continue
        out.append({**m, "label": label(m["provider"], m["model"], user_type)})
    return out


def resolve(model: dict | None, user_type: str) -> tuple[str, str] | None:
    """요청에 실린 모델을 검사. None(자동)이면 None. 허용 목록에 없으면 PermissionError."""
    if not model:
        return None
    provider = str(model.get("provider") or "").strip().lower()
    name = str(model.get("model") or "").strip()
    if not any(m["provider"] == provider and m["model"] == name for m in allowed(user_type)):
        raise PermissionError("허용되지 않은 모델입니다")
    return provider, name


def retry_models(user_type: str, exclude: list[dict] | None = None) -> list[dict]:
    """답이 안 나왔을 때 「다른 모델로 다시 물어보기」 버튼 — 이미 시도한 모델은 뺀다."""
    tried = {(a.get("provider"), a.get("model")) for a in (exclude or [])}
    return [m for m in allowed(user_type) if (m["provider"], m["model"]) not in tried]
