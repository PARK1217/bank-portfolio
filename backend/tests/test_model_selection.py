"""사용자 모델 선택 · 하루 상한 안내 · 모델 설정 권한 · 키 비노출 · 환율 대체 순서."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agents import budget, model_settings
from app.agents import user_models as um
from app.config import settings
from app.service import chatbot
from app.service.admin_auth import CurrentAdmin, require_admin
from app.service.auth import CurrentCustomer, current_customer, get_token_service
from tests.conftest import row

DEMO = 999999
MEMBER = 123456
CHEAP = {"provider": "openai", "model": "gpt-6-luna"}
PRICEY = {"provider": "openai", "model": "gpt-6.2-sol"}
CLAUDE = {"provider": "anthropic", "model": "claude-haiku-5-5"}

TERMS_ROWS = [
    row(31, "TERMS", "예금거래기본약관 · 제5조(예금자보호)", "예금자보호법에 따라 1인당 5천만원까지 보호됩니다.", 0.4),
    row(32, "TERMS", "예금거래기본약관 · 제6조(이자)", "이자는 약정 이율로 계산합니다.", 0.55),
]


@pytest.fixture
def three_models(fake_llm, monkeypatch):
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "k")
    model_settings.set_for_test(None, [CHEAP, PRICEY, CLAUDE])


async def send(tokens, message, model=None, cno=DEMO, audience="USER"):
    res = await chatbot.chat_send(cno, message, None, tokens, audience=audience, model=model)
    await asyncio.sleep(0)
    return res["assistant_message"]


def test_user_type():
    assert um.user_type_of(DEMO, "USER") == "demo"
    assert um.user_type_of(100003, "USER") == "demo"
    assert um.user_type_of(MEMBER, "USER") == "member"
    assert um.user_type_of(990001, "ADMIN") == "admin"


def test_allowed_models_cheap_only_for_customers(three_models, monkeypatch):
    cust = um.allowed("demo")
    assert [(m["provider"], m["model"]) for m in cust] == [("openai", "gpt-6-luna"), ("anthropic", "claude-haiku-5-5")]
    assert cust[0]["label"] == "빠른 답 · gpt-6-luna"  # 고객 화면: 쉬운 이름 + 실제 이름
    adm = um.allowed("admin")
    assert [m["label"] for m in adm] == ["OpenAI gpt-6-luna", "OpenAI gpt-6.2-sol", "Anthropic claude-haiku-5-5"]
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")  # 키 없는 회사 모델은 숨김
    assert [m["model"] for m in um.allowed("member")] == ["gpt-6-luna"]


async def test_disallowed_model_is_refused(db, tokens, three_models):
    with pytest.raises(PermissionError):
        await send(tokens, "예금자보호 한도", model=PRICEY)  # 고객은 비싼 모델 못 고름
    with pytest.raises(PermissionError):
        await send(tokens, "예금자보호 한도", model={"provider": "openai", "model": "gpt-4o"})  # 허용 목록에 없음
    assert db.messages == []  # 아무것도 저장하지 않음


def test_disallowed_model_api_403(db, tokens, three_models):
    from app.api import chatbot as api

    app = FastAPI()
    app.include_router(api.router, prefix="/api")
    app.dependency_overrides[current_customer] = lambda: CurrentCustomer(
        customer_no=DEMO, email="demo@example.test", grade_cd=None, status_cd="ACTIVE", name=None)
    app.dependency_overrides[get_token_service] = lambda: tokens
    c = TestClient(app)
    r = c.post("/api/chatbot/messages", json={"message": "예금자보호 한도", "model": PRICEY})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "E_MODEL_NOT_ALLOWED"
    models = c.get("/api/chatbot/models").json()
    assert [m["model"] for m in models["models"]] == ["gpt-6-luna", "claude-haiku-5-5"]
    assert models["budget_reached"] is False
    assert "test-key" not in r.text and "test-key" not in str(models)


async def test_requested_model_used_and_no_cache(db, tokens, three_models, fake_llm):
    db.search_rows = list(TERMS_ROWS)
    m = await send(tokens, "예금자보호 한도가 얼마인가요", model=CLAUDE)
    assert m["content"] == "가짜 LLM 답변입니다."
    assert m["model_used"] == {"provider": "anthropic", "model": "claude-haiku-5-5", "label": "꼼꼼한 답 · claude-haiku-5-5"}
    n = len(fake_llm.chat_calls())
    await send(tokens, "예금자보호 한도가 얼마인가요", model=CLAUDE)
    assert len(fake_llm.chat_calls()) == n + 1  # 모델을 고르면 캐시를 쓰지 않음(그 모델 답을 원하므로)


async def test_requested_model_fails_offers_others(db, tokens, three_models, fake_llm):
    db.search_rows = list(TERMS_ROWS)

    def answer(system, user, provider, model):
        if provider == "anthropic":
            raise RuntimeError("Error code: 529 overloaded")
        return "다른 모델 답"

    fake_llm.answer = answer
    m = await send(tokens, "예금자보호 한도가 얼마인가요", model=CLAUDE)
    assert m["content"].startswith("선택한 모델(꼼꼼한 답 · claude-haiku-5-5)이 지금 답을 하지 못했어요.")
    assert [(r["provider"], r["model"]) for r in m["retry_models"]] == [("openai", "gpt-6-luna")]  # 실패한 모델은 뺌
    assert len(fake_llm.chat_calls()) == 1  # 고른 모델 하나만 시도
    # 「다른 모델로 다시 물어보기」
    m2 = await send(tokens, "예금자보호 한도가 얼마인가요", model=m["retry_models"][0])
    assert m2["content"] == "다른 모델 답" and m2["model_used"]["model"] == "gpt-6-luna"


async def test_auto_first_fails_second_answers(db, tokens, three_models, fake_llm):
    model_settings.set_for_test({"balanced": [CLAUDE, CHEAP]}, [CHEAP, CLAUDE])

    def answer(system, user, provider, model):
        if provider == "anthropic":
            raise RuntimeError("Error code: 401 invalid x-api-key")
        return "2순위 답"

    fake_llm.answer = answer
    db.search_rows = list(TERMS_ROWS)
    m = await send(tokens, "예금자보호 한도가 얼마인가요")
    assert m["content"] == "2순위 답" and m["model_used"]["provider"] == "openai"


async def test_budget_reached_message(db, tokens, fake_llm, monkeypatch):
    monkeypatch.setattr(settings, "AI_DAILY_BUDGET_USD", 1.0)
    budget.reset_for_test(Decimal("1.2"))
    db.search_rows = list(TERMS_ROWS)
    m = await send(tokens, "예금자보호 한도가 얼마인가요")
    assert m["content"].startswith("오늘 데모 AI 사용 한도에 닿아")
    assert "예금거래기본약관 · 제5조(예금자보호)" in m["content"]
    assert m["budget_reached"] is True and fake_llm.calls == []
    # LLM 이 필요 없는 경로(FAQ 본문 그대로)는 상한과 상관없이 답한다
    db.search_rows = [row(11, "TRANSFER", "이체 한도 변경", "이체 한도는 설정 메뉴에서 바꿉니다.", 0.1)]
    m = await send(tokens, "이체 한도 변경")
    assert m["content"] == "이체 한도는 설정 메뉴에서 바꿉니다."


# --- 관리자 AI 모델 설정 화면 ------------------------------------------------------

@pytest.fixture
def settings_client(db, fake_llm, monkeypatch):
    from app.api import admin_ai_settings

    who = {"emp": "ADMIN001"}
    app = FastAPI()
    app.include_router(admin_ai_settings.router, prefix="/api")
    app.dependency_overrides[require_admin] = lambda: CurrentAdmin(
        employee_no=who["emp"], name="t", auth_level_cd="ADMIN", session_id=1)
    monkeypatch.setattr(settings, "AI_SETTINGS_ADMINS", "E9001")
    saved = {}

    async def _save_chains(pool, chains, by):
        saved["chains"] = (chains, by)

    async def _save_users(pool, models, by):
        saved["users"] = (models, by)

    monkeypatch.setattr(model_settings, "save_chains", _save_chains)
    monkeypatch.setattr(model_settings, "save_user_models", _save_users)
    return TestClient(app), who, saved


def test_settings_view_hides_key_values(settings_client, fake_llm):
    c, who, _ = settings_client
    fake_llm.answer = "ok"
    body = c.get("/api/admin/ai-settings").json()
    assert body["can_save"] is False and "AI_SETTINGS_ADMINS" in body["save_blocked_reason"]
    assert {p["provider"]: p["has_key"] for p in body["providers"]} == {"openai": True, "anthropic": False}
    assert [lv["level"] for lv in body["levels"]] == ["balanced", "fast"]
    assert body["levels"][0]["effective"][0]["check"]["kind"] == "ok"
    assert "test-key" not in str(body)  # 키 값은 어디에도 없음
    assert any(m["model"] == "gpt-6.2-sol" and not m["demo_allowed"] for m in body["catalog"])


def test_save_requires_settings_admin(settings_client, fake_llm):
    c, who, saved = settings_client
    chains = {"balanced": [CHEAP]}
    r = c.put("/api/admin/ai-settings/chains", json={"chains": chains})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "E_AI_SETTINGS_FORBIDDEN"
    assert c.put("/api/admin/ai-settings/user-models", json={"models": [CHEAP]}).status_code == 403
    assert c.post("/api/admin/ai-settings/check", json={**CHEAP, "force": True}).status_code == 403
    assert saved == {}

    who["emp"] = "E9001"
    fake_llm.answer = "ok"
    r = c.put("/api/admin/ai-settings/chains", json={"chains": chains})
    assert r.status_code == 200 and saved["chains"] == ({"balanced": [CHEAP]}, "E9001")


def test_only_checked_models_can_be_saved(settings_client, fake_llm):
    c, who, saved = settings_client
    who["emp"] = "E9001"

    class _E(Exception):
        status_code = 404

    fake_llm.answer = _E("The model `gpt-9` does not exist")
    r = c.put("/api/admin/ai-settings/user-models", json={"models": [{"provider": "openai", "model": "gpt-9"}]})
    assert r.status_code == 422 and r.json()["detail"]["checks"][0]["kind"] == "not_found"
    r = c.put("/api/admin/ai-settings/user-models", json={"models": [CLAUDE]})  # 키 없음
    assert r.status_code == 422 and r.json()["detail"]["checks"][0]["kind"] == "no_key"
    assert "users" not in saved


# --- 환율 대체 순서: 저장값 → USD_KRW_RATE → None ------------------------------------

async def test_fx_fallback_order(db, monkeypatch):
    from app.service import fx_rate

    monkeypatch.setattr(settings, "ECOS_API_KEY", "")
    monkeypatch.setattr(settings, "USD_KRW_RATE", None)
    import app.db as appdb

    assert await fx_rate.usd_krw(appdb.pool) is None  # 저장값 없음·고정값 없음 → 달러로만
    monkeypatch.setattr(settings, "USD_KRW_RATE", 1400.0)
    r = await fx_rate.usd_krw(appdb.pool)
    assert r["rate"] == 1400.0 and r["date"] is None and "USD_KRW_RATE" in r["source"]

    from datetime import datetime

    async def _saved(conn):
        return {"rate": 1388.5, "date": "20261201", "source": fx_rate.SOURCE, "fetched_at": datetime.now()}

    monkeypatch.setattr(fx_rate, "_latest_saved", _saved)
    r = await fx_rate.usd_krw(appdb.pool)
    assert r == {"rate": 1388.5, "date": "20261201", "source": "ECOS 731Y001/0000001"}


async def test_fx_ecos_failure_does_not_leak_key(db, monkeypatch, capsys):
    from app.service import fx_rate

    monkeypatch.setattr(settings, "ECOS_API_KEY", "ECOSSECRET123")
    monkeypatch.setattr(settings, "USD_KRW_RATE", 1400.0)
    fx_rate._mem["checked"] = None

    def _boom(today):
        raise OSError("connection refused")

    monkeypatch.setattr(fx_rate, "_fetch_ecos_sync", _boom)
    import app.db as appdb

    r = await fx_rate.usd_krw(appdb.pool)
    assert r["rate"] == 1400.0
    out = capsys.readouterr()
    assert "ECOSSECRET123" not in out.out + out.err


def test_settings_view_checks_whole_catalog(settings_client, fake_llm):
    """크레딧 없는 모델은 고르기 전부터 「크레딧(잔액) 부족」으로 보인다. 기본 순서는 두 종류 모두 luna → haiku."""
    c, _, _ = settings_client

    class _NoCredit(Exception):
        status_code = 429

    def answer(system, user, provider, model):
        if model == "gpt-6.2-sol":
            raise _NoCredit("Error code: 429 - You have no credits remaining.")
        return "ok"

    fake_llm.answer = answer
    body = c.get("/api/admin/ai-settings").json()
    kinds = {m["model"]: m["check"]["kind"] for m in body["catalog"]}
    assert kinds["gpt-6.2-sol"] == "credit" and kinds["gpt-6-luna"] == "ok"
    assert kinds["claude-haiku-5-5"] == "no_key"  # 이 테스트는 Anthropic 키 없음
    for lv in body["levels"]:
        assert lv["saved"] is None and lv["effective"][0]["model"] == "gpt-6-luna"


def test_customer_api_has_no_token_or_cost_fields(db, tokens, three_models, fake_llm):
    """고객 화면 응답에는 토큰 수·비용(달러·원)·사용액이 없다 — 관리자 화면에서만 본다. 쓴 모델 이름은 남긴다."""
    from app.api import chatbot as api

    app = FastAPI()
    app.include_router(api.router, prefix="/api")
    app.dependency_overrides[current_customer] = lambda: CurrentCustomer(
        customer_no=DEMO, email="demo@example.test", grade_cd=None, status_cd="ACTIVE", name=None)
    app.dependency_overrides[get_token_service] = lambda: tokens
    c = TestClient(app)
    db.search_rows = list(TERMS_ROWS)
    sent = c.post("/api/chatbot/messages", json={"message": "예금자보호 한도가 얼마인가요", "model": CHEAP}).json()
    models = c.get("/api/chatbot/models").json()

    def keys(o):
        if isinstance(o, dict):
            for k, v in o.items():
                yield k
                yield from keys(v)
        elif isinstance(o, list):
            for v in o:
                yield from keys(v)

    banned = ("token", "cost", "usd", "krw", "spent", "limit", "price")
    found = [k for k in keys({"sent": sent, "models": models})
             if any(b in k.lower() for b in banned) and k != "doc_token"]
    assert found == []
    assert sent["assistant_message"]["model_used"]["label"] == "빠른 답 · gpt-6-luna"
    assert set(models) == {"models", "budget_reached"}  # 상한 금액·사용액은 내려주지 않음(닿았는지만)
