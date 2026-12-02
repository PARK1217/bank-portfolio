"""관리자가 고르는 AI 모델 — 작업 종류별 1·2순위 + 사용자에게 보여 줄 모델 (kitten modelChain.ts 와 같은 모양).

- 작업 종류: balanced(일반 답변: 약관·SOP 답변, FAQ 초안), fast(빠른 응답: 답변 평가, 이상거래 설명, 애매한 질문 분류)
- 저장: AI_APP_SETTING(KEY='llm_model_chains' / 'llm_user_models', VALUE jsonb). db/31_ai_settings.sql
- 실제 순서: 관리자 1·2순위 → (둘 다 실패하면) 키가 있는 나머지 기본 모델이 자동 대체.
- 저장 전에 모델마다 짧은 시험 호출(check_model)로 키·크레딧·모델 이름을 확인하고, 실패한 모델은 저장하지 않는다(API 에서 검사).
- 서버 한 대 기준: 저장하면 메모리 값도 바로 바뀐다(재시작 불필요).
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

import structlog

log = structlog.get_logger("agents.model_settings")

PROVIDERS = ("openai", "anthropic")
CHAIN_LEVELS = ("balanced", "fast")
LEVEL_LABEL = {"balanced": "일반 답변", "fast": "빠른 응답"}
MODEL_CHAINS_KEY = "llm_model_chains"
USER_MODELS_KEY = "llm_user_models"
MAX_CHAIN_LENGTH = 2
MAX_USER_MODELS = 8
_MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}$")

_state: dict[str, Any] = {"chains": None, "updated_at": None, "updated_by": None, "user_models": [],
                          "table_ready": False}


def _ref(item: Any) -> tuple[str, str] | str:
    """{provider, model} 하나를 검사. 올바르면 (provider, model), 아니면 오류 문구."""
    if not isinstance(item, dict):
        return "모델은 {provider, model} 이어야 합니다"
    provider = str(item.get("provider") or "").strip().lower()
    model = str(item.get("model") or "").strip()
    if provider not in PROVIDERS:
        return f"모르는 제공사: {provider or '(빈 값)'}"
    if not _MODEL_NAME.match(model):
        return f"모델 이름이 올바르지 않습니다 ({model or '빈 값'})"
    return provider, model


def parse_chains(v: Any) -> dict[str, list[dict]] | str:
    if not isinstance(v, dict):
        return "chains 는 객체여야 합니다"
    out: dict[str, list[dict]] = {}
    for level, lst in v.items():
        if level not in CHAIN_LEVELS:
            return f"모르는 작업 종류: {level}"
        if lst is None:
            continue
        if not isinstance(lst, list) or not 1 <= len(lst) <= MAX_CHAIN_LENGTH:
            return f"{LEVEL_LABEL[level]}: 1순위(필수)와 2순위(선택)만 고를 수 있습니다"
        refs: list[dict] = []
        for item in lst:
            r = _ref(item)
            if isinstance(r, str):
                return f"{LEVEL_LABEL[level]}: {r}"
            if any((x["provider"], x["model"]) == r for x in refs):
                return f"{LEVEL_LABEL[level]}: 1순위와 2순위가 같습니다"
            refs.append({"provider": r[0], "model": r[1]})
        out[level] = refs
    return out


def parse_user_models(v: Any) -> list[dict] | str:
    if not isinstance(v, list):
        return "models 는 배열이어야 합니다"
    if len(v) > MAX_USER_MODELS:
        return f"사용자 모델은 {MAX_USER_MODELS}개까지 고를 수 있습니다"
    out: list[dict] = []
    for item in v:
        r = _ref(item)
        if isinstance(r, str):
            return r
        if not any((x["provider"], x["model"]) == r for x in out):
            out.append({"provider": r[0], "model": r[1]})
    return out


# --- 읽기 -------------------------------------------------------------------

def model_chains() -> dict[str, list[dict]]:
    """지금 적용 중인 관리자 설정(없으면 빈 객체 = 기본 순서)."""
    return _state["chains"] or {}


def user_models() -> list[dict]:
    return list(_state["user_models"])


def is_user_model(provider: str, model: str) -> bool:
    return any(m["provider"] == provider and m["model"] == model for m in _state["user_models"])


def info() -> dict:
    return {"saved": _state["chains"], "updated_at": _state["updated_at"], "updated_by": _state["updated_by"],
            "user_models": _state["user_models"], "can_save_table": _state["table_ready"]}


# --- DB ---------------------------------------------------------------------

async def load(pool) -> None:
    """시작할 때 DB 값 읽기. 테이블이 없거나 실패하면 기본 순서로 동작."""
    try:
        async with pool.acquire() as conn:
            ready = await conn.fetchval(
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_name = 'AI_APP_SETTING'")
            _state["table_ready"] = int(ready or 0) == 1
            if not _state["table_ready"]:
                log.error("ai_settings_table_missing", reason="db/31_ai_settings.sql 미적용 — 기본 모델 순서로 동작")
                return
            rows = await conn.fetch(
                'SELECT "KEY", "VALUE", "UPDATED_AT", "UPDATED_BY" FROM public."AI_APP_SETTING" '
                'WHERE "KEY" = ANY($1::text[])', [MODEL_CHAINS_KEY, USER_MODELS_KEY])
    except Exception:
        _state["table_ready"] = False
        log.exception("ai_settings_load_failed")
        return
    for r in rows:
        value = r["VALUE"]
        if isinstance(value, str):
            value = json.loads(value)
        if r["KEY"] == MODEL_CHAINS_KEY:
            parsed = parse_chains(value)
            if isinstance(parsed, str):
                log.error("ai_model_chains_invalid", error=parsed)
                continue
            _state.update(chains=parsed, updated_at=r["UPDATED_AT"], updated_by=r["UPDATED_BY"])
        else:
            parsed = parse_user_models(value)
            if isinstance(parsed, str):
                log.error("ai_user_models_invalid", error=parsed)
                continue
            _state["user_models"] = parsed
    log.info("ai_model_settings_loaded", chains=_state["chains"], user_models=len(_state["user_models"]))


async def _upsert(pool, key: str, value: Any, by: str | None) -> datetime | None:
    async with pool.acquire() as conn:
        if value is None:
            await conn.execute('DELETE FROM public."AI_APP_SETTING" WHERE "KEY" = $1', key)
            return None
        return await conn.fetchval(
            'INSERT INTO public."AI_APP_SETTING" ("KEY", "VALUE", "UPDATED_AT", "UPDATED_BY") '
            "VALUES ($1, $2::jsonb, now(), $3) "
            'ON CONFLICT ("KEY") DO UPDATE SET "VALUE" = EXCLUDED."VALUE", "UPDATED_AT" = now(), '
            '"UPDATED_BY" = EXCLUDED."UPDATED_BY" RETURNING "UPDATED_AT"',
            key, json.dumps(value, ensure_ascii=False), by)


async def save_chains(pool, chains: dict[str, list[dict]] | None, by: str | None) -> None:
    if not _state["table_ready"]:
        raise RuntimeError("AI_APP_SETTING 테이블이 없습니다(db/31_ai_settings.sql 미적용)")
    value = chains if chains else None
    at = await _upsert(pool, MODEL_CHAINS_KEY, value, by)
    _state.update(chains=value, updated_at=at, updated_by=by if value else None)


async def save_user_models(pool, models: list[dict], by: str | None) -> None:
    if not _state["table_ready"]:
        raise RuntimeError("AI_APP_SETTING 테이블이 없습니다(db/31_ai_settings.sql 미적용)")
    await _upsert(pool, USER_MODELS_KEY, models or None, by)
    _state["user_models"] = list(models)


def set_for_test(chains: dict | None = None, user_models: list[dict] | None = None, table_ready: bool = True) -> None:
    _state.update(chains=chains, user_models=list(user_models or []), table_ready=table_ready,
                  updated_at=None, updated_by=None)
