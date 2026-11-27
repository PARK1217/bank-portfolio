"""config/agents.yaml · config/llm_prices.yaml 읽기.

경로: AGENT_CONFIG_PATH / LLM_PRICE_PATH 가 있으면 그것, 없으면 backend/config/ (컨테이너는 /app/config/).
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from ..config import settings

_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"


def _path(env_value: str, default_name: str) -> Path:
    return Path(env_value) if env_value else _CONFIG_DIR / default_name


@lru_cache(maxsize=1)
def agents_config() -> dict[str, Any]:
    with _path(settings.AGENT_CONFIG_PATH, "agents.yaml").open(encoding="utf-8") as f:
        return yaml.safe_load(f)


@lru_cache(maxsize=1)
def price_table() -> dict[str, Any]:
    p = _path(settings.LLM_PRICE_PATH, "llm_prices.yaml")
    if not p.exists():
        return {}
    with p.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def router_config() -> dict[str, Any]:
    return agents_config()["router"]


def agent_config(agent_id: str) -> dict[str, Any]:
    if agent_id == "router":
        return router_config()
    for a in agents_config()["agents"]:
        if a["id"] == agent_id:
            return a
    raise KeyError(f"agents.yaml 에 없는 에이전트: {agent_id}")


def model_level(agent_id: str) -> str:
    try:
        return agent_config(agent_id).get("model_level") or "balanced"
    except KeyError:
        return "balanced"


def max_steps(agent_id: str) -> int:
    try:
        return int(agent_config(agent_id).get("max_steps") or 8)
    except KeyError:
        return 8


def forbidden_tools() -> list[str]:
    return list(agents_config().get("forbidden_tools") or [])
