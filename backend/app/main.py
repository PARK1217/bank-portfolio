from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .api.account import router as account_router
from .api.account_open import router as account_open_router
from .api.admin_account import router as admin_account_router
from .api.admin_account_action import router as admin_account_action_router
from .api.admin_attach import router as admin_attach_router
from .api.admin_audit import router as admin_audit_router
from .api.admin_auth import router as admin_auth_router
from .api.admin_auto_transfer import router as admin_auto_transfer_router
from .api.admin_customer import router as admin_customer_router
from .api.admin_customer_action import router as admin_customer_action_router
from .api.admin_fds import router as admin_fds_router
from .api.admin_health import router as admin_health_router
from .api.admin_loan import router as admin_loan_router
from .api.admin_loan_contract import router as admin_loan_contract_router
from .api.admin_loan_repay import router as admin_loan_repay_router
from .api.admin_notice import event_router as admin_event_router, notice_router as admin_notice_router
from .api.admin_chatbot import router as admin_chatbot_router
from .api.admin_faq_draft import router as admin_faq_draft_router
from .api.admin_observability import router as admin_observability_router
from .api.admin_agent_runs import router as admin_agent_runs_router
from .api.admin_ai_calls import router as admin_ai_calls_router
from .api.admin_ai_settings import router as admin_ai_settings_router
from .api.admin_overdue import router as admin_overdue_router
from .api.admin_product import router as admin_product_router
from .api.admin_terms import router as admin_terms_router
from .api.admin_transaction import router as admin_transaction_router
from .api.auth import router as auth_router, setup_router
from .api.auto_transfer import router as auto_transfer_router
from .api.chatbot import router as chatbot_router
from .api.favorite_account import router as favorite_account_router
from .api.dashboard import router as dashboard_router
from .api.device import router as device_router
from .api.faq import router as faq_router
from .api.interbank import router as interbank_router
from .api.limit_change import router as limit_change_router
from .api.loan import router as loan_router
from .api.notice import router as notice_router
from .api.notification import router as notification_router
from .api.password import router as password_router
from .api.product import router as product_router
from .api.product_open import router as product_open_router
from .api.security import router as security_router
from .api.signup import router as signup_router
from .api.terms import router as terms_router
from .api.transactions import router as transactions_router
from .api.transfer import router as transfer_router
from .config import settings
from .db import close_pool, get_pool, init_pool
from .exceptions import BankingException
from .logging_setup import get_logger, setup_logging
from .observability import init_tracing
from .middleware import (
    REQUEST_ID_HEADER,
    AdminAuditMiddleware,
    RequestContextMiddleware,
)
from .service.token import InMemoryTokenStore, TokenService

setup_logging()
log = get_logger("app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("app_startup")
    await init_pool()
    # 에이전트 실행 기록 테이블(db/30_agent_trace.sql) 확인 — 없으면 기록만 끄고 동작은 그대로.
    from .agents.tracing import check_schema
    from .db import get_pool as _get_pool

    await check_schema(_get_pool())
    # 관리자 AI 모델 설정(db/31 AI_APP_SETTING) — 없으면 기본 순서(Anthropic → OpenAI)
    from .agents import model_settings as _model_settings

    await _model_settings.load(_get_pool())
    # 단기 토큰 저장소 — 개발 단계는 In-Memory. 운영은 RedisTokenStore 로 교체.
    app.state.token_service = TokenService(InMemoryTokenStore())
    # 챗봇 RAG 코퍼스 (FAQ + 약관) in-memory 로드 — `/app/data` 마운트 또는 docker cp 필요.
    from pathlib import Path

    from .service.chatbot import corpora_stats, load_corpora

    data_dir = Path("/app/data")
    if data_dir.exists():
        load_corpora(data_dir)
        log.info("chatbot_corpora_loaded", **corpora_stats())
    else:
        log.warning("chatbot_corpora_missing", data_dir=str(data_dir))

    # Kafka (가이드 §2.4) — producer + consumer 백그라운드 등록.
    # 브로커 미가동 시 send_event 는 no-op 으로 graceful degrade.
    from .service import kafka as kafka_svc
    from .service.account_verify import (
        handle_external_bank_verify,
        handle_verify_reply,
    )
    from .service.chatbot import handle_llm_call_trace
    from .service.external_settlement import handle_external_bank_settlement
    from .service.fds_pipeline import handle_fds_evaluation
    from .service.rag_eval_log import handle_rag_evaluation
    from .service.transfer import (
        handle_settlement_completed,
        handle_settlement_requested,
    )

    await kafka_svc.start_producer()
    await kafka_svc.start_consumer(
        kafka_svc.TOPIC_SETTLEMENT_REQUESTED,
        handle_settlement_requested,
        concurrency=4,  # 인스턴스 분산 병렬 소비. 단일 프로세스라 ~1.6배에서 plateau
        # → 그 이상은 백엔드 replica 여러 대 필요 (docs/kafka-lab.md 처리량 개선 로그)
    )
    await kafka_svc.start_consumer(
        kafka_svc.TOPIC_CHATBOT_LLM_CALLS,
        handle_llm_call_trace,
    )
    await kafka_svc.start_consumer(
        kafka_svc.TOPIC_CHATBOT_RAG_EVALS,
        handle_rag_evaluation,
    )
    # 타행 계좌검증 — 외부 은행 시뮬 consumer (req 토픽) + 호출자 측 reply consumer.
    await kafka_svc.start_consumer(
        kafka_svc.TOPIC_ACCOUNT_VERIFY_REQ,
        handle_external_bank_verify,
        group_id="external-bank-simulator",
    )
    await kafka_svc.start_consumer(
        kafka_svc.TOPIC_ACCOUNT_VERIFY_REPLY,
        handle_verify_reply,
        group_id="verify-reply-consumer",
    )
    # 타행 정산 — 외부 은행 시뮬 consumer(req: SETTLE/QUERY) + 완료 이벤트 종결 consumer.
    await kafka_svc.start_consumer(
        kafka_svc.TOPIC_SETTLEMENT_BANK_REQ,
        handle_external_bank_settlement,
        group_id="external-bank-settlement-sim",
    )
    await kafka_svc.start_consumer(
        kafka_svc.TOPIC_SETTLEMENT_COMPLETED,
        handle_settlement_completed,
        group_id="settlement-completed-consumer",
    )
    # FDS 분류기 — 거래 후 비동기 평가 (룰+ML+LLM).
    await kafka_svc.start_consumer(
        kafka_svc.TOPIC_FDS_TRANSACTION_DETECTED,
        handle_fds_evaluation,
    )

    # 자동이체 실행 워커 — AUTO_TRANSFER ACTIVE 스캔 + AUTO_TRANSFER_EXEC 적재.
    import asyncio as _asyncio

    from .service import admin_health, ai_call_purge, auto_transfer_worker, settlement_recon_worker

    auto_transfer_task = _asyncio.create_task(auto_transfer_worker.run())
    # 정산 대사 워커 — IN_DOUBT(무응답) 이체를 외부은행 재조회로 SETTLED/REVERSED 확정.
    settlement_recon_task = _asyncio.create_task(settlement_recon_worker.run())
    # 외부 통신망 헬스 스냅 워커 — EXTERNAL_API_HEALTH 5분 적재 (Phase 6 §9.2.3).
    external_health_task = _asyncio.create_task(admin_health.worker_loop())
    # AI 호출 기록 원문 정리 — 보관 기간(기본 30일) 지난 원문 칸을 6시간마다 비움(숫자는 남김).
    ai_call_purge_task = _asyncio.create_task(ai_call_purge.run())
    # FDS IsolationForest 모델 부팅 학습 — 시드+검증 누적 거래로 fit + pkl 저장.
    # 실패해도 graceful degrade (score 가 중립값 0.5 반환).
    try:
        from .service import fds_anomaly
        await fds_anomaly.ensure_model()
    except Exception:
        log.exception("fds_anomaly_init_failed")

    yield

    auto_transfer_task.cancel()
    settlement_recon_task.cancel()
    external_health_task.cancel()
    ai_call_purge_task.cancel()
    for _t in (auto_transfer_task, settlement_recon_task, external_health_task, ai_call_purge_task):
        try:
            await _t
        except _asyncio.CancelledError:
            pass
    await kafka_svc.stop_consumers()
    await kafka_svc.stop_producer()
    await close_pool()
    log.info("app_shutdown")


app = FastAPI(title="bank-portfolio API", version="0.1.0", lifespan=lifespan)

# Phoenix / OTLP 트레이스 — 가이드 §9.2.2. 미설정 시 graceful no-op.
init_tracing(app)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[REQUEST_ID_HEADER],
)
# /api/admin/* 자동 감사. RequestContextMiddleware 보다 먼저 add → 실행 순서는 나중 (Starlette LIFO),
# 즉 request_id 가 binding 된 다음에 감사 미들웨어가 돌도록 한다.
app.add_middleware(AdminAuditMiddleware)
app.add_middleware(RequestContextMiddleware)


@app.exception_handler(BankingException)
async def banking_exception_handler(request: Request, exc: BankingException):
    # 비즈니스 룰 위반(잔액부족 등)은 WARN, 시스템/외부 오류는 ERROR.
    payload = dict(
        code=exc.code,
        http_status=exc.http_status,
        message=exc.message,
        details=exc.details,
    )
    if exc.http_status >= 500:
        log.error("banking_exception", **payload)
    else:
        log.warning("banking_exception", **payload)
    return JSONResponse(
        status_code=exc.http_status,
        content={
            "code": exc.code,
            "message": exc.message,
            "request_id": getattr(request.state, "request_id", None),
        },
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    # 예상 외 예외 — 절대 raw 메시지/스택을 응답에 노출하지 않는다.
    log.exception("unhandled_exception")
    return JSONResponse(
        status_code=500,
        content={
            "code": "E_INTERNAL_ERROR",
            "message": "내부 오류가 발생했습니다.",
            "request_id": getattr(request.state, "request_id", None),
        },
    )


# 프론트엔드는 모든 도메인 API 를 `/api/<도메인>/...` 로 호출한다 (frontend/lib/api.ts BASE_URL + 호출부).
# 도메인 라우터들은 `/api` 하위로만 마운트하고, `/`·`/health` 같은 인프라 엔드포인트는
# prefix 없이 그대로 둔다.
api = APIRouter(prefix="/api")
api.include_router(auth_router)
api.include_router(setup_router)
api.include_router(security_router)
api.include_router(device_router)
api.include_router(password_router)
api.include_router(signup_router)
# limit_change_router 는 account_router(prefix="/accounts") 와 prefix 공유 —
# batch `/accounts/limit-change-status` (static, depth 2) 가 account_router 의
# `/{account_token}` (동적, depth 2) 에 흡수되지 않도록 먼저 mount.
# FastAPI 는 등록 순서대로 매칭하므로 static 우선이 핵심.
api.include_router(limit_change_router)
api.include_router(account_router)
api.include_router(interbank_router)
api.include_router(transactions_router)
api.include_router(dashboard_router)
# product_open_router 가 `/products/{id}/terms`, `/products/{id}/open-*`, `/products/complete/{token}`
# 같이 더 구체적인 path 를 가지므로 product_router(`/{product_id}` 동적 path) 보다 먼저 등록.
# account_open_router 는 OP-009 적금 가입 → 자동이체 자동 등록 통합 (`/products/{id}/open-installment`).
api.include_router(product_open_router)
api.include_router(account_open_router)
api.include_router(product_router)
api.include_router(terms_router)
# auto_transfer / favorite_account 라우터는 transfer_router 보다 먼저 등록 —
# transfer_router 의 `/{tx_token}` catch-all 이 `/transfer/auto`, `/transfer/favorites`,
# `/transfer/scheduled` 등을 가로채는 것을 방지.
api.include_router(favorite_account_router)
api.include_router(auto_transfer_router)
api.include_router(transfer_router)
api.include_router(loan_router)
api.include_router(admin_auth_router)
# admin_loan_repay/contract 가 `/admin/loans/repayments` 와 `/admin/loans/contracts` (literal) 를 갖는다.
# admin_loan_router 의 POST `/{application_id}/predict` / admin_attach 의 `/{application_id}/attachments`
# 와는 GET/POST·segment 수·int 캐스팅 차이로 충돌하지 않지만, literal-first 컨벤션 준수.
api.include_router(admin_loan_repay_router)
api.include_router(admin_loan_contract_router)
api.include_router(admin_loan_router)
api.include_router(admin_attach_router)
# admin_overdue 가 /admin/customers/overdue 와 /admin/customers/{cust}/overdue 를 갖고,
# admin_customer 가 /admin/customers 와 /admin/customers/{cust_no} 를 갖는다.
# overdue 라우터를 먼저 등록해 /overdue 경로가 {cust_no} 다이내믹과 안 부딪히게 한다.
api.include_router(admin_overdue_router)
api.include_router(admin_chatbot_router)
# admin_*_action 라우터를 base customer/account 라우터보다 먼저 등록 — literal segment
# (`/{cust}/status`, `/{cust}/grade` 등) 가 base 의 `/{customer_no}` GET 보다 우선 매칭되도록.
api.include_router(admin_customer_action_router)
api.include_router(admin_customer_router)
api.include_router(admin_fds_router)
api.include_router(admin_account_action_router)
api.include_router(admin_account_router)
api.include_router(admin_transaction_router)
api.include_router(admin_auto_transfer_router)
api.include_router(admin_audit_router)
api.include_router(admin_observability_router)
api.include_router(admin_agent_runs_router)
api.include_router(admin_ai_calls_router)
api.include_router(admin_ai_settings_router)
api.include_router(admin_faq_draft_router)
api.include_router(admin_health_router)
api.include_router(admin_notice_router)
api.include_router(admin_event_router)
api.include_router(admin_terms_router)
api.include_router(admin_product_router)
api.include_router(chatbot_router)
api.include_router(notification_router)
api.include_router(notice_router)
api.include_router(faq_router)
app.include_router(api)


@app.get("/")
async def root():
    return {"service": "bank-portfolio", "status": "ok"}


@app.get("/health")
async def health():
    pool = get_pool()
    async with pool.acquire() as conn:
        one = await conn.fetchval("SELECT 1")
        tables = await conn.fetchval(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema = 'public'"
        )
    return {"db": "up" if one == 1 else "down", "public_tables": tables}