"""FDS Phase C — LLM 자연어 설명.

거래 컨텍스트 + 발동된 룰 + ML anomaly 점수를 LLM 에 보내 사용자가 한 눈에
이해할 수 있는 한국어 3-4문장 설명을 생성. REMARK 컬럼에 저장.

설계
- 기존 `service/llm.py:chat_completion` 그대로 재사용 — Groq/Mistral/HuggingFace fallback.
- Phoenix span 자동 적재 (init_tracing 이 HTTPXClientInstrumentor 로 LLM 호출 추적).
- LLM 응답이 실패하면 룰 desc 슬래시 결합으로 fallback (회귀 안전).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import structlog

from .fds_rules import RULES_META
from .llm import chat_completion

log = structlog.get_logger("fds_llm_explain")


_SYSTEM_PROMPT = (
    "너는 다온뱅크의 의심거래 분석가야. 거래 정보와 자동 탐지 결과(탐지 사유·ML)를 받아서, "
    "고객이 직관적으로 이해할 수 있게 3~4문장의 한국어로 정리해. "
    "원칙: (1) 입력으로 받은 탐지 사유와 ML 점수만 근거로 쓴다. (2) 추측·과장 금지. "
    "(3) 첫 문장은 핵심 의심 사유, 마지막 문장은 본인 거래가 아니면 신고 안내. "
    "(4) 친근하지만 단정적인 어조로 작성. 길이 200자 이내. "
    "(5) '룰', 'R_XXX', '점수', 'z-score', 'σ', 'ML' 같은 내부 용어·코드는 답변에 절대 쓰지 말 것 — "
    "사유는 평범한 일상어(예: '심야 시간대', '평소보다 큰 금액', '해외에서 접속')로 풀어 설명."
)


def _build_user_prompt(
    *,
    tx_time: datetime,
    amount_krw: int,
    counterpart_masked: str | None,
    is_interbank: bool,
    fired_rules: list[str],
    rule_features: dict[str, Any],
    ml_anomaly: float,
    personal_avg: float | None,
    rule_descs: list[str] | None = None,
) -> str:
    # LLM 에는 룰 코드(R_NIGHT 등)는 노출하지 않고 사람 설명만 전달
    # — 모델이 입력을 그대로 베껴 사용자에게 'R_NIGHT 룰 발동' 같은 문구가 새는 사고 방지.
    # rule_descs: 이상거래 설명 에이전트가 도구(get_rule_descriptions)로 받은 설명. 없으면 RULES_META 에서 바로.
    if rule_descs is None:
        rule_descs = [RULES_META.get(r, ("?", 0))[0] for r in fired_rules]
    rule_desc = "\n".join(f"- {d}" for d in rule_descs) or "- (없음)"
    z = rule_features.get("zscore")
    avg = personal_avg or rule_features.get("avg") or 0
    body = [
        (
            f"평소 평균 거래액: {int(avg):,}원" if avg else "평소 거래 표본 부족"
        ),
        f"이번 거래: {amount_krw:,}원 / {tx_time.strftime('%Y-%m-%d %H:%M')}",
        f"이체 유형: {'타행' if is_interbank else '당행'}",
        f"수취인: {counterpart_masked or '미상'}",
        f"탐지된 사유 ({len(fired_rules)}건):\n{rule_desc}",
        (
            f"이상 정도: {ml_anomaly:.2f} (0=평소와 비슷, 1=많이 다름)"
            + (f", 평소 대비 {z:+.1f}배 큼" if isinstance(z, (int, float)) and z else "")
        ),
    ]
    return "\n".join(body)


def _owner_of(customer_no: int | None) -> str:
    from ..agents.user_models import user_type_of

    return user_type_of(customer_no, "USER") if customer_no is not None else "member"


async def explain(
    *,
    tx_time: datetime,
    amount_krw: int,
    counterpart_masked: str | None,
    is_interbank: bool,
    fired_rules: list[str],
    rule_features: dict[str, Any],
    ml_anomaly: float,
    personal_avg: float | None = None,
    customer_no: int | None = None,
    customer_name: str | None = None,
) -> str:
    """LLM 자연어 설명 생성. 실패 시 룰 desc 슬래시 결합으로 fallback.

    고객 실명은 외부 LLM 에 보내지 않는다(설명에 필요 없음, 2026-12-02 공통 작업 8). customer_name 은
    예전 호출과의 호환용으로만 받고 쓰지 않는다. customer_no 로 내용 주인(데모·회원)을 정해
    회원이면 호출 기록에 원문 없이 숫자·구조만 남긴다.

    이상거래 설명 에이전트(fds_explain_agent) — 노드 1개 그래프로 실행:
    도구 get_rule_descriptions(규칙 코드 → 사람 설명) → LLM 1회 → 실패하면 규칙 설명을 이어 붙임.
    점수·임계값·FDS_DETECTION INSERT 는 fds_pipeline(정해진 코드)에 그대로 있다.
    실행 기록 요약에는 고객 이름을 넣지 않는다(규칙 개수·이상 정도만).
    """
    if not fired_rules:
        return ""

    from ..agents.graph import run_single
    from ..agents.tools import call_tool

    async def _run(_inp: dict) -> dict:
        descs = await call_tool("fds_explain_agent", "get_rule_descriptions", {"fired_rules": list(fired_rules)})
        user_prompt = _build_user_prompt(
            tx_time=tx_time,
            amount_krw=amount_krw,
            counterpart_masked=counterpart_masked,
            is_interbank=is_interbank,
            fired_rules=fired_rules,
            rule_features=rule_features,
            ml_anomaly=ml_anomaly,
            personal_avg=personal_avg,
            rule_descs=descs,
        )
        try:
            text = await chat_completion(
                _SYSTEM_PROMPT, user_prompt, max_tokens=320, agent_id="fds_explain_agent"
            )
        except Exception:
            log.exception("fds_llm_explain_failed")
            text = None
        if text:
            # 응답 길이 200자 한도 (REMARK varchar(1000) 안전 마진)
            return {"text": text.strip()[:900], "llm": True}
        # Fallback — 룰 desc 슬래시 결합 (기존 REMARK 포맷과 호환)
        return {"text": " / ".join(descs), "llm": False}

    out = await run_single(
        entry="fds", agent_id="fds_explain_agent", fn=_run,
        inputs={"summary": f"이상거래 설명 — 규칙 {len(fired_rules)}건, 이상 정도 {ml_anomaly:.2f}"},
        outcome_of=lambda r: ("ok", "explained") if r["llm"] else ("error", "fallback_rules"),
        content_owner=_owner_of(customer_no),
    )
    return out["text"]
