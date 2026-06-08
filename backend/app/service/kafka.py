"""Kafka producer/consumer wrapper — 가이드 §2.4 결제망 시뮬레이션 + RAG 트레이스.

설계
- **Producer**: 앱 lifespan 에서 1회 start → 모듈 전역 싱글톤. JSON 직렬화.
- **Consumer**: lifespan 에서 백그라운드 태스크로 등록. 토픽별 핸들러 함수 매핑.
- 브로커 다운 시 graceful: producer/consumer start 가 실패해도 앱은 살아남고
  `send_event` 는 no-op (구조화 로그로 흔적만). 발표 데모 안정성 우선.

토픽
- `transfer.settlement.requested` — 타행이체 INIT 시 발행, consumer 가 100~500ms 후 SETTLED 처리
- `transfer.settlement.completed` — settlement 완료 후 (향후 notification consumer 등에서 활용)
- `chatbot.llm.calls`            — LLM 호출 trace, consumer 가 AI_LLM_CALL_LOG INSERT (Phase 6 Phoenix 연동 후보)
- `chatbot.rag.evaluations`       — RAG 응답 평가 (Faithfulness 등, Phase 6)
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Awaitable, Callable

import structlog
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, TopicPartition

from ..observability import get_tracer

log = structlog.get_logger("kafka")
_tracer = get_tracer("banking.kafka")

# 핸들러 실패 시 재시도 정책 (docs/kafka-lab.md 실험 2). 소진하면 <topic>.dlq 로 격리.
_MAX_RETRIES = 3
_RETRY_BACKOFF_S = (1, 2, 4)  # attempt 1·2·3 사이 대기 (지수 backoff)
DLQ_SUFFIX = ".dlq"

# 토픽 상수
TOPIC_SETTLEMENT_REQUESTED = "transfer.settlement.requested"
TOPIC_SETTLEMENT_COMPLETED = "transfer.settlement.completed"
TOPIC_CHATBOT_LLM_CALLS = "chatbot.llm.calls"
TOPIC_CHATBOT_RAG_EVALS = "chatbot.rag.evaluations"
# 계좌 검증 — 타행 예금주 조회용 request-reply 패턴.
TOPIC_ACCOUNT_VERIFY_REQ = "transfer.account.verify.requested"
TOPIC_ACCOUNT_VERIFY_REPLY = "transfer.account.verify.replies"
# FDS 분류기 — 거래 발생 시 비동기 평가 (룰 + ML + LLM)
TOPIC_FDS_TRANSACTION_DETECTED = "fds.transaction.detected"
# 외부은행 정산 — request-reply (정산 요청 + 대사 상태조회 공용). kind=SETTLE|QUERY 로 분기.
#   타행에 "정산해줘/상태알려줘" 요청 → 외부은행 시뮬이 결과 회신. 무응답(ACK 유실) 시 IN_DOUBT.
TOPIC_SETTLEMENT_BANK_REQ = "transfer.settlement.bank.requested"
TOPIC_SETTLEMENT_BANK_REPLY = "transfer.settlement.bank.replies"

_BOOTSTRAP = os.getenv("KAFKA_BOOTSTRAP", "kafka:9092")
_GROUP_PREFIX = os.getenv("KAFKA_GROUP_PREFIX", "bank-portfolio")

_producer: AIOKafkaProducer | None = None
_consumer_tasks: list[asyncio.Task] = []
_consumer_objs: list[AIOKafkaConsumer] = []


# ---------------------------------------------------------------------------
# Producer
# ---------------------------------------------------------------------------

async def start_producer() -> None:
    global _producer
    if _producer is not None:
        return
    try:
        p = AIOKafkaProducer(
            bootstrap_servers=_BOOTSTRAP,
            value_serializer=lambda v: json.dumps(v, ensure_ascii=False).encode("utf-8"),
            key_serializer=lambda k: str(k).encode("utf-8") if k is not None else None,
            acks="all",
            # 멱등 producer — 네트워크 재시도 시 broker 가 시퀀스로 중복 발행을 걸러냄
            # (docs/kafka-lab.md 실험 2). aiokafka 는 enable_idempotence=True 면
            # acks=all 강제 + max_in_flight≤5 를 자동 적용.
            enable_idempotence=True,
        )
        await p.start()
        _producer = p
        log.info("kafka_producer_started", bootstrap=_BOOTSTRAP)
    except Exception as exc:
        log.error("kafka_producer_start_failed", error=str(exc))
        _producer = None  # send_event 가 no-op 으로 동작


async def stop_producer() -> None:
    global _producer
    if _producer is None:
        return
    try:
        await _producer.stop()
    except Exception:
        log.exception("kafka_producer_stop_failed")
    _producer = None


async def send_event(topic: str, payload: dict[str, Any], key: str | None = None) -> bool:
    """이벤트 발행. 브로커 다운 시 False 반환 (앱 흐름은 영향 받지 않음)."""
    if _producer is None:
        log.warning("kafka_send_skipped_no_producer", topic=topic)
        return False
    # OpenTelemetry messaging 컨벤션 — span.kind=PRODUCER 가 의미 있는 trace 트리.
    with _tracer.start_as_current_span(f"kafka.publish {topic}") as span:
        span.set_attribute("messaging.system", "kafka")
        span.set_attribute("messaging.destination.name", topic)
        span.set_attribute("messaging.operation", "publish")
        if key:
            span.set_attribute("messaging.kafka.message.key", str(key))
        # 메시지 본문 일부 (debug 용, 너무 크면 잘림)
        try:
            import json as _json
            span.set_attribute("messaging.message.body.preview", _json.dumps(payload, ensure_ascii=False)[:500])
        except Exception:
            pass
        try:
            await _producer.send_and_wait(topic, value=payload, key=key)
            return True
        except Exception as exc:
            span.record_exception(exc)
            log.error("kafka_send_failed", topic=topic, error=str(exc))
            return False


# ---------------------------------------------------------------------------
# Consumer
# ---------------------------------------------------------------------------

async def start_consumer(
    topic: str,
    handler: Callable[[dict[str, Any]], Awaitable[None]],
    group_id: str | None = None,
    concurrency: int = 1,
) -> None:
    """토픽 1개 + 핸들러 함수 1개로 백그라운드 컨슈머 시작.

    concurrency>1 이면 같은 그룹에 컨슈머 인스턴스를 N개 띄운다. 토픽 파티션이 N개 이상이면
    카프카가 파티션을 N개 컨슈머에 분배 → 병렬 처리(처리량 ~N배). 각 인스턴스는 그대로
    수동 commit·재시도·DLQ 안전 로직을 유지한다 (docs/kafka-lab.md 처리량 개선).
    """
    gid = f"{_GROUP_PREFIX}.{group_id or topic.replace('.', '-')}"
    # DLQ 자기 자신은 무한 루프 방지를 위해 재시도/재DLQ 하지 않음.
    is_dlq = topic.endswith(DLQ_SUFFIX)

    async def _start_one(idx: int) -> None:
        try:
            c = AIOKafkaConsumer(
                topic,
                bootstrap_servers=_BOOTSTRAP,
                group_id=gid,
                # 역직렬화는 일부러 여기서 안 함 — 깨진 메시지(poison pill)가 컨슈머
                # 이터레이션 자체를 크래시시키지 않도록 _loop 안에서 try 로 감싼다.
                auto_offset_reset="latest",  # 백테스트 회피 — 새 메시지만 처리
                # 수동 commit — 핸들러 성공 후에만 offset 저장 (at-least-once 보장).
                # 처리 전 죽으면 도장이 없어 재전달 → 누락 0 (중복은 핸들러 멱등으로 방어).
                enable_auto_commit=False,
            )
            await c.start()
        except Exception as exc:
            log.error("kafka_consumer_start_failed", topic=topic, error=str(exc))
            return

        _consumer_objs.append(c)
        log.info("kafka_consumer_started", topic=topic, group=gid, instance=idx)

        async def _to_dlq(msg, value, error: str) -> None:
            """실패 메시지를 <topic>.dlq 로 격리 발행. value 는 파싱된 dict 또는 원문 미리보기 문자열."""
            key_str = msg.key.decode("utf-8") if isinstance(msg.key, (bytes, bytearray)) else msg.key
            ok = await send_event(
                topic + DLQ_SUFFIX,
                {
                    "original_value": value,
                    "original_key": key_str,
                    "error": error,
                    "source_topic": topic,
                    "partition": msg.partition,
                    "offset": msg.offset,
                },
                key=key_str,
            )
            if ok:
                log.error("kafka_handler_dlq", topic=topic, key=key_str, offset=msg.offset, error=error)
            else:
                # producer 다운 등으로 DLQ 발행 실패 — 메시지 추적 흔적만 남김 (육안 알람 대상).
                log.critical("kafka_dlq_publish_failed", topic=topic, offset=msg.offset, error=error)

        async def _handle_with_retry(msg, value) -> None:
            """핸들러를 최대 _MAX_RETRIES 회 재시도. 다 실패하면 DLQ 로."""
            last_err = ""
            for attempt in range(_MAX_RETRIES):
                try:
                    await handler(value)
                    return
                except Exception as exc:  # noqa: BLE001 — 핸들러 예외는 메시지 단위로 격리
                    last_err = f"{type(exc).__name__}: {exc}"
                    log.warning(
                        "kafka_handler_retry", topic=topic, attempt=attempt + 1,
                        max=_MAX_RETRIES, key=msg.key, error=last_err,
                    )
                    if attempt < _MAX_RETRIES - 1:
                        await asyncio.sleep(_RETRY_BACKOFF_S[attempt])
            if is_dlq:
                # DLQ 컨슈머가 또 실패 — 무한루프 방지로 로그만.
                log.critical("kafka_dlq_handler_failed", topic=topic, offset=msg.offset, error=last_err)
            else:
                await _to_dlq(msg, value, last_err)

        async def _loop() -> None:
            try:
                async for msg in c:
                    # ① 역직렬화 — utf-8-sig 로 BOM 도 허용. 깨진 메시지는 루프를 죽이지 않고 DLQ 로.
                    try:
                        value = json.loads(msg.value.decode("utf-8-sig"))
                    except Exception as exc:  # noqa: BLE001 — poison pill 격리
                        err = f"deserialize_failed: {type(exc).__name__}: {exc}"
                        log.error("kafka_deserialize_failed", topic=topic, offset=msg.offset, error=err)
                        if not is_dlq:
                            raw = msg.value.decode("utf-8", errors="replace")[:500] if msg.value else None
                            await _to_dlq(msg, raw, err)
                    else:
                        # ② 핸들러 (재시도 + DLQ)
                        await _handle_with_retry(msg, value)
                    # ③ 처리(또는 DLQ 격리) 끝난 메시지만 offset 진행.
                    try:
                        await c.commit({TopicPartition(msg.topic, msg.partition): msg.offset + 1})
                    except Exception:
                        log.exception("kafka_commit_failed", topic=topic, offset=msg.offset)
            except asyncio.CancelledError:
                log.info("kafka_consumer_cancelled", topic=topic)
                raise
            except Exception:
                log.exception("kafka_consumer_loop_crashed", topic=topic)

        task = asyncio.create_task(_loop(), name=f"kafka-consumer-{topic}-{idx}")
        _consumer_tasks.append(task)

    for i in range(max(1, concurrency)):
        await _start_one(i)


# ---------------------------------------------------------------------------
# Request-Reply (correlation_id 기반 in-memory Future map)
# ---------------------------------------------------------------------------
#
# 사용 패턴 (호출자):
#     correlation_id = await register_reply(future)
#     await send_event(REQ_TOPIC, {..., "correlation_id": correlation_id})
#     try:
#         reply = await asyncio.wait_for(future, timeout=3)
#     except asyncio.TimeoutError:
#         unregister_reply(correlation_id)
#
# 리플라이 컨슈머는 메시지 받으면 `resolve_reply(correlation_id, payload)`.

_pending_replies: dict[str, asyncio.Future] = {}


def register_reply() -> tuple[str, asyncio.Future]:
    """correlation_id 와 await 대상 Future 생성·등록."""
    import uuid

    cid = uuid.uuid4().hex
    fut: asyncio.Future = asyncio.get_event_loop().create_future()
    _pending_replies[cid] = fut
    return cid, fut


def resolve_reply(correlation_id: str, payload: dict[str, Any]) -> None:
    """리플라이 컨슈머가 메시지 도착 시 호출. 대응 Future 가 없으면 무시."""
    fut = _pending_replies.pop(correlation_id, None)
    if fut is not None and not fut.done():
        fut.set_result(payload)


def unregister_reply(correlation_id: str) -> None:
    """타임아웃·취소 시 정리."""
    _pending_replies.pop(correlation_id, None)


async def stop_consumers() -> None:
    for task in _consumer_tasks:
        task.cancel()
    for task in _consumer_tasks:
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    for c in _consumer_objs:
        try:
            await c.stop()
        except Exception:
            log.exception("kafka_consumer_stop_failed")
    _consumer_tasks.clear()
    _consumer_objs.clear()
