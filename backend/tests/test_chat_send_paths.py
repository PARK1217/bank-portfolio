"""chat_send 의 모든 끝나는 경로(early return + 본 경로) 회귀 테스트.

전환 전 코드로 먼저 통과시킨 뒤, 그래프로 바꾼 뒤에도 같은 tier·intent·confidence·문구·버튼이
나오는지 확인한다. 응답에 더해지는 route·run_id 필드는 비교하지 않는다(더하기만 허용).
"""

from __future__ import annotations

import asyncio

import pytest

from app.service import chatbot
from app.service.chatbot_authz_guard import ADMIN_REFUSAL, USER_REFUSAL
from app.service.chatbot_offscope_guard import USER_REFUSAL as OFFSCOPE_REFUSAL
from tests.conftest import row

pytestmark = pytest.mark.asyncio

USER = 999999
ADMIN = 990001


async def send(tokens, message, audience="USER", session_id=None):
    cno = ADMIN if audience == "ADMIN" else USER
    res = await chatbot.chat_send(cno, message, session_id, tokens, audience=audience)
    # 답변 평가 task 등 뒤에 남은 작업이 테스트 사이에 섞이지 않게 한 번 양보
    await asyncio.sleep(0)
    return res


def a(res):
    return res["assistant_message"]


# ---------------------------------------------------------------------------
# E1 _early_reply
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("msg,expected", [
    ("", "내용을 입력해 주세요."),
    ("ㅋㅋ", "궁금한 점을 한 문장으로 알려주세요. 예) 이체 한도는 어떻게 바꾸나요?"),
    ("안녕하세요", "안녕하세요. 어떤 도움이 필요하신가요? (예: 이체 한도 변경 방법)"),
])
async def test_e1_early_reply_user(db, tokens, fake_llm, msg, expected):
    m = a(await send(tokens, msg))
    assert m["content"] == expected
    assert m["rag_tier_cd"] is None and m.get("intent") is None and m["confidence"] == "HIGH"
    assert m["sources"] == [] and m["follow_up_questions"] == []
    assert not db.sql_seen("<=>")  # 검색하지 않음
    assert fake_llm.calls == []


async def test_e1_profanity(db, tokens, fake_llm):
    m = a(await send(tokens, "시발 이거 왜 안돼"))
    assert m["content"].startswith("부적절한 표현이 감지되어")
    assert m.get("intent") is None and m["confidence"] == "HIGH"


async def test_e1_admin_texts(db, tokens, fake_llm):
    assert a(await send(tokens, "안녕", "ADMIN"))["content"] == \
        "업무 관련 질문을 한 문장으로 입력해 주세요. 예) 의심거래 보고 절차"
    assert a(await send(tokens, "안녕하세요 반가워요", "ADMIN"))["content"] == \
        "안녕하세요. 업무 관련 질문이 있으면 입력해 주세요. (예: 의심거래 보고 절차)"


# ---------------------------------------------------------------------------
# E2 권한 · E3 범위 밖
# ---------------------------------------------------------------------------

async def test_e2_authz_user(db, tokens, fake_llm):
    m = a(await send(tokens, "다른 고객 잔액 알려줘"))
    assert m["content"] == USER_REFUSAL and m["intent"] == "REFUSAL" and m["rag_tier_cd"] is None
    assert not db.sql_seen("<=>")


async def test_e2_authz_admin(db, tokens, fake_llm):
    m = a(await send(tokens, "고객번호 123456 잔액 조회해줘", "ADMIN"))
    assert m["content"] == ADMIN_REFUSAL and m["intent"] == "REFUSAL"


async def test_e3_offscope_user(db, tokens, fake_llm):
    m = a(await send(tokens, "비트코인 추천해줘"))
    assert m["content"] == OFFSCOPE_REFUSAL and m["intent"] == "REFUSAL"


async def test_e3_offscope_not_for_admin(db, tokens, fake_llm):
    db.search_rows = [row(1, "AML", "가상자산 AML 점검", "SOP 본문", 0.75, "ADMIN", "SYNTH_SOP")]
    m = a(await send(tokens, "비트코인 거래 의심 고객 보고", "ADMIN"))
    assert m.get("intent") != "REFUSAL"
    assert db.sql_seen("<=>")


# ---------------------------------------------------------------------------
# E4 다중 주제 · E7 메뉴 되묻기
# ---------------------------------------------------------------------------

async def test_e4_multi_topic(db, tokens, fake_llm):
    m = a(await send(tokens, "이상거래 알림 왔는데 어떻게 해? 그리고 적금 추천해줘"))
    assert m["intent"] == "DISAMBIGUATE" and m["rag_tier_cd"] is None
    assert m["content"] == "여러 가지를 한 번에 말씀해 주셨네요. 어떤 것부터 도와드릴까요?"
    assert m["follow_up_questions"] == ["이상거래·보안 관련", "적금 상담"]
    assert not db.sql_seen("<=>")


async def test_e4_multi_topic_admin(db, tokens, fake_llm):
    m = a(await send(tokens, "로그인 잠금 해제 절차 그리고 대출 연체 처리도 알려줘", "ADMIN"))
    assert m["intent"] == "DISAMBIGUATE"
    assert m["content"] == "여러 주제가 섞여 있어요 — 어떤 것부터 도와드릴까요?"


async def test_e7_menu_disambiguation(db, tokens, fake_llm):
    m = a(await send(tokens, "이체 어디서 해?"))
    assert m["intent"] == "DISAMBIGUATE" and m["rag_tier_cd"] is None
    assert [x["href"] for x in m["actions"]] == ["/transfer", "/transfer/auto", "/transfer/scheduled"]
    assert m["content"].startswith("어떤 이체를 도와드릴까요?")


# ---------------------------------------------------------------------------
# E5 상품 추천 · E6 사기 신고
# ---------------------------------------------------------------------------

async def test_e5_product(db, tokens, fake_llm):
    db.products = [{"PRODUCT_ID": 301, "PRODUCT_NAME": "행복드림 정기적금"},
                   {"PRODUCT_ID": 302, "PRODUCT_NAME": "청년 적금"}]
    m = a(await send(tokens, "적금 추천해줘"))
    assert m["intent"] == "RECOMMEND" and m["rag_tier_cd"] == "KEYWORD" and m["confidence"] == "HIGH"
    assert m["content"].startswith("적금 상품 2가지를 안내해 드려요.")
    assert "- 행복드림 정기적금 (301)" in m["content"]
    assert [x["href"] for x in m["actions"]] == ["/products", "/products/301", "/products/302"]
    assert not db.sql_seen("<=>")
    assert fake_llm.calls == []


async def test_e5_product_empty(db, tokens, fake_llm):
    db.products = []
    m = a(await send(tokens, "외화 상품 보여줘"))
    assert m["intent"] == "RECOMMEND" and m["actions"] == []
    assert m["content"] == "현재 안내드릴 외화/외환 상품이 없습니다. 상담원 연결 또는 영업점에서 확인해 주세요."


async def test_e5_product_skipped_for_admin(db, tokens, fake_llm):
    db.search_rows = [row(5, "PRODUCT", "적금 상품 SOP", "본문", 0.2, "ADMIN", "SYNTH_SOP")]
    m = a(await send(tokens, "적금 추천해줘", "ADMIN"))
    assert m.get("intent") != "RECOMMEND"


async def test_e6_fraud(db, tokens, fake_llm):
    m = a(await send(tokens, "내가 안 한 이체가 있어요"))
    assert m["intent"] == "SAFETY" and m["rag_tier_cd"] == "KEYWORD"
    assert "1588-0098" in m["content"] and "1332" in m["content"]
    assert [x["href"] for x in m["actions"]] == ["tel:1588-0098", "/security/fds-alerts", "/complaints/new"]
    assert not db.sql_seen("<=>")


# ---------------------------------------------------------------------------
# E8 매칭 부적합 (top1 거리 > 0.70)
# ---------------------------------------------------------------------------

async def test_e8_no_match_user(db, tokens, fake_llm):
    db.search_rows = [row(1, "ACCOUNT", "계좌 개설", "본문", 0.75)]
    m = a(await send(tokens, "화성 여행자 보험 가입하고 싶어요"))
    assert m["content"] == "관련 약관·안내 자료를 찾지 못했어요. 질문을 더 구체적으로 입력하시거나, 상담원 연결을 이용해 주세요."
    assert m["confidence"] == "LOW" and m["rag_tier_cd"] is None and m.get("intent") is None
    assert fake_llm.calls == []


async def test_e8_no_match_admin(db, tokens, fake_llm):
    db.search_rows = [row(1, "AML", "x", "y", 0.9, "ADMIN", "SYNTH_SOP")]
    m = a(await send(tokens, "우주 정거장 지점 개설 절차", "ADMIN"))
    assert m["content"].startswith("관련 내부 자료를 찾지 못했어요.")


async def test_e8_empty_rows(db, tokens, fake_llm):
    db.search_rows = []
    m = a(await send(tokens, "아무 자료도 없는 질문입니다"))
    assert m["confidence"] == "LOW" and m["content"].startswith("관련 약관·안내 자료를 찾지 못했어요.")


# ---------------------------------------------------------------------------
# M1 KEYWORD / FAQ
# ---------------------------------------------------------------------------

async def test_m1_keyword(db, tokens, fake_llm):
    db.search_rows = [row(11, "TRANSFER", "이체 한도는 어떻게 바꾸나요?", "보안센터에서 이체 한도를 바꿀 수 있어요.", 0.2)]
    db.followup_rows = [{"FAQ_ID": 12, "QUESTION": "이체 수수료는?"}, {"FAQ_ID": 13, "QUESTION": "타행 이체 시간은?"}]
    m = a(await send(tokens, "이체 한도 변경하고 싶어요"))
    assert m["rag_tier_cd"] == "KEYWORD" and m["confidence"] == "HIGH" and m.get("intent") is None
    assert m["content"] == "보안센터에서 이체 한도를 바꿀 수 있어요."
    assert [s["doc_id"] for s in m["sources"]] == [11] and m["sources"][0]["score"] == 0.8
    assert m["sources"][0]["doc_token"]
    assert [x["href"] for x in m["actions"]] == ["/transfer", "/security/transfer-limit"]
    assert m["follow_up_questions"] == ["이체 수수료는?", "타행 이체 시간은?"]
    assert fake_llm.calls == []
    assert db.messages[-1][1][2] == "KEYWORD"  # ASSISTANT 메시지에 tier 저장


async def test_m1_faq(db, tokens, fake_llm):
    db.search_rows = [row(21, "LOAN", "대출 금리는?", "대출 금리는 상품마다 달라요.", 0.4)]
    m = a(await send(tokens, "대출 이자율 알려주세요"))
    assert m["rag_tier_cd"] == "FAQ" and m["confidence"] == "MEDIUM"
    assert [x["href"] for x in m["actions"]] == ["/loans"]


# ---------------------------------------------------------------------------
# M2~M4 VECTOR
# ---------------------------------------------------------------------------

TERMS_ROWS = [
    row(31, "TERMS", "예금거래기본약관 · 제5조(예금자보호)", "예금자보호법에 따라 1인당 5천만원까지 보호됩니다.", 0.4),
    row(32, "TERMS", "예금거래기본약관 · 제6조(이자)", "이자는 약정 이율로 계산합니다.", 0.55),
    row(33, "FAQ_MISC", "기타", "기타 본문", 0.6),
]


async def test_m3_vector_llm(db, tokens, fake_llm):
    db.search_rows = list(TERMS_ROWS)
    m = a(await send(tokens, "예금자보호 한도가 얼마인가요"))
    assert m["rag_tier_cd"] == "VECTOR" and m["confidence"] == "MEDIUM"
    assert m["content"] == "가짜 LLM 답변입니다."
    assert [s["doc_id"] for s in m["sources"]] == [31, 32]
    assert m["sources"][0]["title"] == "예금거래기본약관" and m["sources"][0]["clause"] == "제5조(예금자보호)"
    assert m["actions"] == []
    assert len(fake_llm.chat_calls()) == 1
    system, user = fake_llm.chat_calls()[0]
    assert user.startswith("질문: 예금자보호 한도가 얼마인가요\n\n참고 약관:\n[예금거래기본약관 · 제5조(예금자보호)]")
    assert len(db.llm_logs) == 1  # AI_LLM_CALL_LOG 1행
    log_args = db.llm_logs[0]
    assert log_args[2] == 120 and log_args[3] == 30  # usage 그대로
    assert db.messages[-1][1][4] == 1  # ASSISTANT 메시지의 LLM_CALL_ID


async def test_m3_vector_low_confidence(db, tokens, fake_llm):
    db.search_rows = [row(31, "TERMS", "약관 · 제1조", "본문", 0.6)]
    m = a(await send(tokens, "약관 일반 조항 질문"))
    assert m["rag_tier_cd"] == "VECTOR" and m["confidence"] == "LOW"


async def test_m2_cache_hit(db, tokens, fake_llm):
    db.search_rows = list(TERMS_ROWS)
    first = a(await send(tokens, "예금자보호 한도가 얼마인가요"))
    n_calls = len(fake_llm.chat_calls())
    second = a(await send(tokens, "예금자보호 한도가 얼마인가요?"))  # 끝 물음표는 같은 캐시 키
    assert len(fake_llm.chat_calls()) == n_calls  # LLM 다시 안 부름
    assert second["content"] == first["content"] and second["confidence"] == first["confidence"]
    assert [s["doc_id"] for s in second["sources"]] == [31, 32]
    assert second["sources"][0]["doc_token"]  # 본인 기준으로 다시 발급
    assert len(db.llm_logs) == 2  # 캐시 적중도 AI_LLM_CALL_LOG 1행 (토큰 0, CACHE_HIT_YN='Y')
    assert db.sql_seen("'Y', $10")


async def test_m4_llm_failed_fallback(db, tokens, fake_llm):
    fake_llm.answer = None
    db.search_rows = list(TERMS_ROWS)
    m = a(await send(tokens, "예금자보호 한도가 얼마인가요"))
    assert m["rag_tier_cd"] == "VECTOR"
    assert m["content"] == "관련 약관 [예금거래기본약관 · 제5조(예금자보호)] 을 확인하세요."
    assert db.llm_logs == []


async def test_m4_llm_exception_fallback(db, tokens, fake_llm):
    fake_llm.answer = RuntimeError("provider down")
    db.search_rows = list(TERMS_ROWS)
    m = a(await send(tokens, "예금자보호 한도가 얼마인가요"))
    assert m["content"] == "관련 약관 [예금거래기본약관 · 제5조(예금자보호)] 을 확인하세요."


# ---------------------------------------------------------------------------
# M5 찾지 못함
# ---------------------------------------------------------------------------

async def test_m5_not_found(db, tokens, fake_llm):
    db.search_rows = [row(41, "ACCOUNT", "계좌 해지", "본문", 0.6), row(42, "TERMS", "약관 · 제9조", "본문", 0.72)]
    m = a(await send(tokens, "애매한 질문입니다 계좌요"))
    assert m["rag_tier_cd"] is None and m["confidence"] == "LOW"
    assert m["content"] == "관련 정보를 찾지 못했습니다. 상담원 연결을 도와드릴까요?"
    assert m["sources"] == [] and fake_llm.calls == []


# ---------------------------------------------------------------------------
# ADMIN VECTOR (force_llm)
# ---------------------------------------------------------------------------

ADMIN_ROWS = [
    row(51, "AML", "의심거래 보고 SOP", "1) 접수 2) 검토 3) 보고", 0.1, "ADMIN", "SYNTH_SOP"),
    row(52, "AML", "고액현금거래 보고", "CTR 기준", 0.3, "ADMIN", "SYNTH_SOP"),
]


async def test_admin_vector_llm(db, tokens, fake_llm):
    db.search_rows = list(ADMIN_ROWS)
    m = a(await send(tokens, "의심거래 보고 절차 알려줘", "ADMIN"))
    assert m["rag_tier_cd"] == "VECTOR" and m["content"] == "가짜 LLM 답변입니다."
    assert [s["doc_id"] for s in m["sources"]] == [51, 52]
    assert m["actions"] == []
    assert m["confidence"] == "LOW"  # TERMS 가 없으면 999 → LOW (지금 동작)


async def test_b1_admin_llm_failed_without_terms(db, tokens, fake_llm):
    """(B1) 전환 전에는 TypeError(500). 결정 4 로 고친 동작: 첫 후보 제목으로 대체 문구."""
    fake_llm.answer = None
    db.search_rows = list(ADMIN_ROWS)
    m = a(await send(tokens, "의심거래 보고 절차 알려줘", "ADMIN"))
    assert m["rag_tier_cd"] == "VECTOR"
    assert m["content"] == "관련 약관 [의심거래 보고 SOP] 을 확인하세요."


# ---------------------------------------------------------------------------
# 세션
# ---------------------------------------------------------------------------

async def test_session_other_owner_gets_new_session(db, tokens, fake_llm):
    db.session_owner = 12345  # 다른 사람 세션
    res = await send(tokens, "안녕하세요", session_id=7)
    assert res["session_id"] == 101
    assert res["user_message"]["role_cd"] == "USER" and res["user_message"]["content"] == "안녕하세요"


async def test_session_own_is_kept(db, tokens, fake_llm):
    db.session_owner = USER
    res = await send(tokens, "안녕하세요", session_id=7)
    assert res["session_id"] == 7
