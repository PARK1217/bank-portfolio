"""실행 메뉴 되묻기 가드 — 하위 갈래가 있는 메뉴 요청은 바로 라우팅하지 않고
"어떤 걸 도와드릴까요?"로 한 번 되묻고 선택지(이동 버튼)를 준다.

문제: "이체 어디서 해?" 처럼 갈래를 특정하지 않은 요청이 RAG 에서 자동이체 FAQ 로
매칭되면 자동이체로 직행해버림. 사용자 의도(즉시/자동/예약 중 무엇?)를 확인 안 함.

동작: RAG 앞단 가드(상품추천 가드와 같은 위치). 갈래를 특정하지 않은 실행 메뉴 요청이면
      선택지 버튼(actions) + intent="DISAMBIGUATE" 로 되묻는다. 특정 갈래를 명시했거나
      (예: "자동이체 등록") 이동성 문맥이 아니면(예: "이체 내역/한도/수수료") 그대로 통과 → RAG.

확장: 새 실행 메뉴는 _MENUS 에 항목만 추가하면 된다 (이체 외 다른 메뉴도 동일 패턴).
프론트는 msg.actions 를 네비게이션 버튼으로, intent=DISAMBIGUATE 를 핸드오프 숨김으로 이미 처리.
"""

from __future__ import annotations

import re

# 이동/실행 의도 신호 — "어디서/어떻게/하려면/하고 싶어" 등. 갈래 미특정 요청 판별용.
_ACTION_INTENT = re.compile(
    r"어디|어떻게|하려|하고\s*싶|할래|하고파|하는\s*법|방법|하나요|합니까|"
    r"할\s*수\s*있|시작|메뉴|해\s*줘|해\s*줄|가능"
)

# 하위 갈래가 있는 실행 메뉴 레지스트리. 새 메뉴는 여기에 추가.
_MENUS: list[dict] = [
    {
        "name": "TRANSFER",
        # 이 메뉴로 가려는 신호
        "trigger": re.compile(r"이체|송금|돈\s*(을|를)?\s*보내|계좌\s*이체"),
        # 갈래를 이미 특정했거나(자동/예약/즉시…) 이동이 아닌 문맥(내역/한도/수수료…)이면 되묻지 않음
        "specific": re.compile(
            r"자동\s*이체|정기\s*이체|예약\s*이체|스케줄|매달|매월|즉시\s*이체|바로\s*이체|"
            r"불러오|받은\s*이체|즐겨찾기|자주\s*쓰는|한도|내역|수수료|취소|철회|실패|오류|"
            r"안\s*(돼|됨|되)|얼마|제한|기록"
        ),
        "prompt": (
            "어떤 이체를 도와드릴까요? 바로 보내는 즉시이체, 매달 정기적으로 보내는 자동이체, "
            "원하는 날짜에 예약하는 예약이체 중에서 선택해 주세요."
        ),
        "choices": [
            {"label": "즉시이체", "href": "/transfer", "kind": "primary"},
            {"label": "자동이체", "href": "/transfer/auto", "kind": "primary"},
            {"label": "예약이체", "href": "/transfer/scheduled", "kind": "secondary"},
        ],
    },
]


def detect_menu_disambiguation(message: str) -> dict | None:
    """갈래 미특정 실행 메뉴 요청이면 {"answer", "actions"} 반환, 아니면 None."""
    text = (message or "").strip()
    if not text:
        return None
    for menu in _MENUS:
        if not menu["trigger"].search(text):
            continue
        if menu["specific"].search(text):
            continue  # 특정 갈래·비이동 문맥 → RAG 로 통과
        # 이동 의도 신호가 있거나, 아주 짧은 메뉴 단독 입력이면 되묻기.
        if _ACTION_INTENT.search(text) or len(text) <= 8:
            return {"answer": menu["prompt"], "actions": list(menu["choices"])}
    return None
