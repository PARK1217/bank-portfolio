"""백오피스 실행 흐름 API — 권한(감사 로그와 같음) · 기록 꺼짐 · 그래프 강조."""

from __future__ import annotations

import uuid
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agents import tracing
from app.api import admin_agent_runs, admin_audit
from app.service import agent_runs
from app.service.admin_auth import require_admin


def _deps(router):
    return {(r.path, d.call) for r in router.routes for d in r.dependant.dependencies}


def test_same_permission_as_audit_log():
    audit_calls = {c for _, c in _deps(admin_audit.router)}
    run_calls = {c for _, c in _deps(admin_agent_runs.router)}
    assert require_admin in audit_calls
    assert run_calls == {require_admin}
    for r in admin_agent_runs.router.routes:  # 모든 경로가 require_admin
        assert any(d.call is require_admin for d in r.dependant.dependencies), r.path


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(admin_agent_runs.router, prefix="/api")
    app.dependency_overrides[require_admin] = lambda: object()
    return TestClient(app)


def test_requires_admin_token(db):
    app = FastAPI()
    app.include_router(admin_agent_runs.router, prefix="/api")
    from app.exceptions import AuthError

    # 앱 전체에서는 AuthError 가 401 로 바뀐다(main.py 예외 처리). 여기서는 예외 자체를 확인.
    with pytest.raises(AuthError):
        TestClient(app).get("/api/admin/agent-runs")


def test_list_when_trace_disabled(client):
    tracing.set_schema_ok(False)
    body = client.get("/api/admin/agent-runs").json()
    assert body == {"items": [], "total": 0, "trace_enabled": False}
    assert client.get("/api/admin/agent-runs/usage?days=1").json()["trace_enabled"] is False


def test_list_and_404(client):
    assert client.get("/api/admin/agent-runs?days=7&status=ok").json()["trace_enabled"] is True
    assert client.get(f"/api/admin/agent-runs/{uuid.uuid4()}").status_code == 404
    assert client.get("/api/admin/agent-runs/not-a-uuid").status_code == 404
    assert client.get("/api/admin/agent-runs?status=weird").status_code == 422


def test_graph_highlights_visited(client, monkeypatch):
    run = {"entry": "chat", "steps": [
        {"kind": "guard", "name": "pre_guard"}, {"kind": "router", "name": "router"},
        {"kind": "agent", "name": "faq_agent"}, {"kind": "tool", "name": "search_knowledge"},
        {"kind": "router", "name": "router_llm"}, {"kind": "agent", "name": "product_agent"},
        {"kind": "finalize", "name": "finalize"}]}

    async def _get(rid):
        return run

    monkeypatch.setattr(agent_runs, "get_run", _get)
    body = client.get(f"/api/admin/agent-runs/graph?run_id={uuid.uuid4()}").json()
    assert body["visited"] == ["__start__", "pre_guard", "router", "faq_agent", "router_llm", "product_agent",
                               "finalize", "__end__"]
    assert "class __start__,pre_guard,router,faq_agent,router_llm,product_agent,finalize,__end__ visited;" in body["mermaid"]
    assert "search_knowledge" not in body["visited"]


def test_run_row_mapping():
    now = datetime(2026, 1, 1, 9, 0, 0)
    r = {"RUN_ID": uuid.uuid4(), "PARENT_RUN_ID": None, "STARTED_AT": now, "FINISHED_AT": now,
         "ENTRY": "chat", "USER_REF": "CUSTOMER:****99", "AUDIENCE_CD": "USER", "SESSION_ID": 1,
         "REQUEST_SUMMARY": "q", "ROUTE": "faq_agent", "STATUS": "ok", "OUTCOME": "vector_llm",
         "TOTAL_INPUT_TOKENS": 10, "TOTAL_OUTPUT_TOKENS": 5, "TOTAL_COST_KRW": None, "ERROR": None}
    out = agent_runs._run(r)  # db/31 전 행: 달러·사용자 구분 칸이 없어도 None
    assert out["cost_usd"] is None and out["user_type"] is None and out["requested_model"] is None
    r2 = {**r, "TOTAL_COST_USD": 0.0012, "USER_TYPE": "demo", "REQUESTED_MODEL": "openai:gpt-6-luna"}
    out2 = agent_runs._run(r2)
    assert out2["cost_usd"] == 0.0012 and out2["user_type"] == "demo" and out2["requested_model"] == "openai:gpt-6-luna"
    assert out["cost_krw"] is None and out["duration_ms"] == 0 and out["route"] == "faq_agent"
