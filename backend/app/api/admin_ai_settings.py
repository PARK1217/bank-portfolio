"""관리자 — AI 모델 설정 (kitten AiModelPanel 과 같은 모양).

권한: 보기는 require_admin(감사 로그와 같음). 저장·강제 시험 호출은 AI_SETTINGS_ADMINS 에 있는 사번만
(공개 데모 관리자 계정 ADMIN001 이 로그인 화면에 미리 입력돼 있어서).

엔드포인트
- GET  /api/admin/ai-settings              키 있음/없음(값 없음), 작업 종류별 지금 순서, 고를 수 있는 모델(단가표), 시험 결과(10분 기억)
- POST /api/admin/ai-settings/check        모델 하나 시험 호출 {provider, model, force}
- PUT  /api/admin/ai-settings/chains       작업 종류별 1·2순위 저장 {chains} — 시험 통과한 모델만, null 이면 기본으로
- PUT  /api/admin/ai-settings/user-models  사용자에게 보여 줄 모델 저장 {models} — 시험 통과한 모델만
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException

from ..agents import budget, model_settings as ms
from ..agents.config import agents_config, price_table
from ..agents.llm import DEFAULT_MODELS, PROVIDER_LABEL, cached_check, check_model, has_key, models_for
from ..agents.user_models import is_cheap
from ..config import settings
from ..db import get_pool
from ..service.admin_auth import CurrentAdmin, require_admin

router = APIRouter(prefix="/admin/ai-settings", tags=["admin-ai-settings"])


def _can_save(admin: CurrentAdmin) -> bool:
    return admin.employee_no in settings.settings_admins


def _require_saver(admin: CurrentAdmin) -> None:
    if not _can_save(admin):
        raise HTTPException(status_code=403, detail={
            "code": "E_AI_SETTINGS_FORBIDDEN",
            "message": "모델 설정은 지정한 관리자만 바꿀 수 있어요(AI_SETTINGS_ADMINS). 지금은 보기만 됩니다."})


def _catalog() -> list[dict]:
    out = []
    for provider, models in ((price_table().get("models") or {}).items()):
        if provider not in ms.PROVIDERS:
            continue
        for model, p in (models or {}).items():
            out.append({"provider": provider, "model": model, "label": f"{PROVIDER_LABEL[provider]} {model}",
                        "user_label": p.get("user_label"), "input_per_1m_usd": p.get("input"),
                        "output_per_1m_usd": p.get("output"), "status": p.get("status"),
                        "demo_allowed": is_cheap(provider, model), "check": cached_check(provider, model)})
    return out


def _agents_by_level() -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {lv: [] for lv in ms.CHAIN_LEVELS}
    for a in agents_config()["agents"]:
        lv = a.get("model_level")
        if lv in out:
            out[lv].append({"id": a["id"], "name": a["name"]})
    rc = agents_config()["router"]
    out.setdefault(rc.get("model_level", "fast"), []).append({"id": "router", "name": rc["name"]})
    return out


@router.get("")
async def get_settings(admin: CurrentAdmin = Depends(require_admin)) -> dict:
    agents = _agents_by_level()
    # 화면을 열 때 지금 순서의 1·2순위만 시험(10분 기억 — 열 때마다 돈이 나가지 않게). 같은 모델은 한 번, 동시에.
    levels = []
    for lv in ms.CHAIN_LEVELS:
        probe = next((a["id"] for a in agents.get(lv, []) if a["id"] != "router"), "faq_agent")
        effective = [{"provider": p, "model": m, "label": f"{PROVIDER_LABEL[p]} {m}"} for p, m in models_for(probe)]
        levels.append({"level": lv, "label": ms.LEVEL_LABEL[lv], "agents": agents.get(lv, []),
                       "saved": (ms.model_chains().get(lv) or None), "effective": effective})
    # 단가표의 모든 모델도 같이 시험 — 크레딧이 없는 모델(예: 이 키로 gpt-6.2-sol)이 고르기 전부터 「사용 불가」로 보이게.
    # 키 없는 회사는 호출 없이 바로 no_key. 결과는 10분 기억이라 화면을 다시 열어도 다시 부르지 않는다.
    catalog = _catalog()
    pairs = list(dict.fromkeys(
        [(e["provider"], e["model"]) for lv in levels for e in lv["effective"][:2]]
        + [(c["provider"], c["model"]) for c in catalog]))
    results = dict(zip(pairs, await asyncio.gather(*(check_model(p, m) for p, m in pairs))))
    for lv in levels:
        for e in lv["effective"][:2]:
            e["check"] = results[(e["provider"], e["model"])]
    for c in catalog:
        c["check"] = results[(c["provider"], c["model"])]
    info = ms.info()
    return {
        "providers": [{"provider": p, "label": PROVIDER_LABEL[p], "has_key": has_key(p),
                       "default_model": DEFAULT_MODELS[p]} for p in ms.PROVIDERS],
        "levels": levels,
        "user_models": [{**m, "label": f"{PROVIDER_LABEL[m['provider']]} {m['model']}",
                         "demo_allowed": is_cheap(m["provider"], m["model"]),
                         "check": cached_check(m["provider"], m["model"])} for m in ms.user_models()],
        "catalog": catalog,
        "updated_at": info["updated_at"], "updated_by": info["updated_by"],
        "can_save": _can_save(admin) and info["can_save_table"],
        "save_blocked_reason": None if _can_save(admin) else "AI_SETTINGS_ADMINS 에 없는 계정이라 보기만 됩니다",
        "table_ready": info["can_save_table"],
        "budget": await budget.status(get_pool()),
    }


@router.post("/check")
async def post_check(body: dict[str, Any] = Body(...), admin: CurrentAdmin = Depends(require_admin)) -> dict:
    provider = str(body.get("provider") or "").strip().lower()
    model = str(body.get("model") or "").strip()
    if provider not in ms.PROVIDERS or not model:
        raise HTTPException(status_code=422, detail={"code": "E_VALIDATION", "message": "provider·model 을 확인해 주세요."})
    force = bool(body.get("force"))
    if force or not cached_check(provider, model):
        _require_saver(admin)  # 새로 돈이 드는 시험 호출은 저장 권한이 있는 계정만
    return await check_model(provider, model, force=force)


async def _all_ok(refs: list[dict]) -> list[dict]:
    """모델마다 시험(10분 기억). 실패한 것 목록을 돌려준다."""
    bad = []
    for r in refs:
        res = await check_model(r["provider"], r["model"])
        if not res["ok"]:
            bad.append(res)
    return bad


@router.put("/chains")
async def put_chains(body: dict[str, Any] = Body(...), admin: CurrentAdmin = Depends(require_admin)) -> dict:
    _require_saver(admin)
    raw = body.get("chains")
    if raw is None:
        await ms.save_chains(get_pool(), None, admin.employee_no)
        return {"saved": None}
    parsed = ms.parse_chains(raw)
    if isinstance(parsed, str):
        raise HTTPException(status_code=422, detail={"code": "E_VALIDATION", "message": parsed})
    bad = await _all_ok([r for lst in parsed.values() for r in lst])
    if bad:
        raise HTTPException(status_code=422, detail={"code": "E_MODEL_CHECK_FAILED",
                                                     "message": "확인된 모델만 저장할 수 있어요", "checks": bad})
    try:
        await ms.save_chains(get_pool(), parsed, admin.employee_no)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail={"code": "E_SETTINGS_TABLE", "message": str(e)})
    return {"saved": parsed}


@router.put("/user-models")
async def put_user_models(body: dict[str, Any] = Body(...), admin: CurrentAdmin = Depends(require_admin)) -> dict:
    _require_saver(admin)
    parsed = ms.parse_user_models(body.get("models"))
    if isinstance(parsed, str):
        raise HTTPException(status_code=422, detail={"code": "E_VALIDATION", "message": parsed})
    bad = await _all_ok(parsed)
    if bad:
        raise HTTPException(status_code=422, detail={"code": "E_MODEL_CHECK_FAILED",
                                                     "message": "확인된 모델만 저장할 수 있어요", "checks": bad})
    try:
        await ms.save_user_models(get_pool(), parsed, admin.employee_no)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail={"code": "E_SETTINGS_TABLE", "message": str(e)})
    return {"saved": parsed}
