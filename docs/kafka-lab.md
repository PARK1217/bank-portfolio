# 카프카 실험 기록 (Lab Notebook)

> 개념·구조 설명은 [`kafka-guide.md`](./kafka-guide.md) 에 있다. 이 파일은
> **"내가 실제로 뭘 바꿨고, 측정했더니 어떻게 됐나"** 의 로그다. 작업할 때마다 한 줄씩 채운다.
> 각 실험은 **문제 → 가설 → 변경 → 측정 → 결과(before→after) → 결론** 순서로 적는다.

---

## 진행 현황 한눈에

| # | 실험 | 상태 | 핵심 결과 (한 줄) |
|---|---|---|---|
| 1 | Kafka UI 도입 (lag 가시화) | ✅ 완료 | localhost:8090 에서 토픽 6 / 컨슈머그룹 6 / lag 0 실시간 확인. 파티션1·RF1 약점 눈으로 확인됨 |
| 2 | 멱등 producer + 수동 commit + DLQ | ✅ 완료 | poison 메시지 3회 재시도 후 .dlq 격리, 컨슈머 생존(LAG 0). 역직렬화 크래시·settlement 재전달 버그도 같이 차단 |
| 3 | settlement 파이프라인 부하(burst-drain) | ✅ 완료 | 100건 burst → ~3.3 msg/s로 drain. 단일 파티션+순차 처리+300ms 인공지연이 천장. 손실·중복·DLQ 0 |
| 4 | Chaos — broker/consumer kill | ⬜ 예정 | — |
| 5 | acks·파티션 A/B 비교 | ⬜ 예정 | — |

> 상태: ⬜ 예정 / 🟨 진행중 / ✅ 완료

---

## 실험 1 — Kafka UI 도입 (lag 가시화)  ✅ 완료

- **문제**: 컨슈머가 얼마나 밀렸는지(lag) 볼 방법이 없음. "잘 도는지" 를 눈으로 확인 불가.
- **변경**: `docker-compose.yml` 에 `provectuslabs/kafka-ui` 컨테이너 1개 추가.
  - 호스트 포트 **8090** → 컨테이너 8080 (흔한 8080 회피, 기존 스택 분리 관례).
  - `KAFKA_CLUSTERS_0_BOOTSTRAPSERVERS: kafka:9092` 로 브로커 연결, `depends_on: kafka(healthy)`.
- **측정 방법**: `docker compose up -d kafka-ui` → 헬스(`/actuator/health`) → 토픽/컨슈머그룹/lag 조회.
- **결과 (before → after)**:

  | 항목 | before | after |
  |---|---|---|
  | lag 확인 수단 | 없음 (깜깜이) | localhost:8090 웹 UI + REST API |
  | 인식된 토픽 | — | 6개 (settlement / fds / verify req·reply / chatbot llm·rag) |
  | 컨슈머 그룹 | — | 6개 전부 ACTIVE (각 live consumer-id 연결) |
  | 현재 lag | — | 전 그룹 **0** (밀림 없음) |
  | 토픽 구성 | — | 전부 **partition=1, replication-factor=1** ← 약점 육안 확인 |

- **결론 / 다음**:
  - kafka-ui 가 broker 메타데이터를 정상 수신 → 앞으로 부하/장애 실험의 **계측 도구로 확정**.
  - UI 가 곧바로 보여준 `partition=1 / RF=1` 이 guide 7·8·10장에서 지적한 약점의 **실물 증거**.
    → 실험 2(멱등·DLQ)·실험 3(부하) 진행하면서 이 화면으로 lag 가 쌓였다 빠지는지 관찰한다.
  - 운영 메모: 읽기 전용 관측 도구라 broker 다운돼도 앱 흐름과 무관. (스크린샷은 8090 접속해 토픽/컨슈머 탭 캡처)

---

## 실험 2 — 멱등 producer + 수동 commit + DLQ  ✅ 완료

- **문제**: 핸들러가 도중에 죽으면 중복 처리(이중 정산) 또는 누락 가능. 실패 메시지가 어디 갔는지 모름.
- **가설**: `enable_idempotence=True` + `auto_commit=False`(성공 후 수동 commit) + 실패 시 DLQ 발행 → 무중복 + 무손실.
- **변경 (4곳)**:
  - `kafka.py` producer: `enable_idempotence=True` (중복 발행 차단).
  - `kafka.py` consumer: `enable_auto_commit=False` → 핸들러 성공 후 `commit({TopicPartition: offset+1})`.
  - `kafka.py` loop: 핸들러 **3회 재시도(1s→2s→4s)** → 소진 시 `<topic>.dlq` 격리. 전 토픽 공통.
  - `transfer.py` `handle_settlement_requested`: **멱등 가드** 추가 — 이미 SETTLED/REVERSED면 skip
    (재전달 시 random 재굴림으로 SETTLED 이체가 REVERSE 되는 자금복원 버그 차단).
  - `fds_pipeline.py` `handle_fds_evaluation`: bytes→dict 시그니처 버그 수정.

- **테스트하다 추가로 잡은 것**:
  - poison pill: 깨진 메시지 1건이 `async for` 역직렬화 단계에서 터지면 `_loop` 전체가
    크래시 → 토픽 컨슈머가 죽고 LAG 무한 누적. 역직렬화를 루프 안 try로 옮기고
    `utf-8-sig`(BOM 허용), 파싱 실패도 DLQ 격리하게 보강. (상세는 아래 트러블슈팅 ①)

- **결과 (before → after)**:

  | 항목 | before | after |
  |---|---|---|
  | 핸들러 실패 메시지 | 로그 한 줄 후 증발 | 3회 재시도 → `.dlq` 격리 (원본+에러+offset 보존) |
  | 깨진 메시지(poison) | 컨슈머 루프 크래시 → 영구 정지 | DLQ 격리 후 정상 진행, 컨슈머 생존 |
  | 처리 전 죽음 | offset 선커밋 시 누락 가능 | 수동 commit → 재전달로 누락 0 |
  | 재전달 중복 | settlement 이중정산/자금복원 위험 | 멱등 가드로 no-op |
  | 발행 중복 | 네트워크 재시도 시 가능 | `enable_idempotence`로 차단 |

- **검증 로그 (실제)**:
  ```
  kafka_handler_retry  attempt=1 error="KeyError: 'from_account_no'"   06:44:49
  kafka_handler_retry  attempt=2 ...                                   06:44:50   (+1s)
  kafka_handler_retry  attempt=3 ...                                   06:44:52   (+2s)
  kafka_handler_dlq    offset=1                                        06:44:52
  # DLQ 토픽 실물:
  {"original_value":{"transfer_id":777777},"error":"KeyError: 'from_account_no'",
   "source_topic":"transfer.settlement.requested","partition":0,"offset":1}
  # 컨슈머 그룹: CURRENT-OFFSET=2 / LOG-END=2 / LAG=0 (poison 후에도 생존)
  ```

- **결론 / 다음**:
  - DLQ·재시도·멱등·poison 방어 모두 런타임 검증 완료. 손실/중복 0.
  - settlement 멱등 가드는 코드+논리 검증까지 됨 → **실험 4(broker/consumer kill)** 에서
    실제 재전달을 유발해 "가드 없을 때 vs 있을 때" 자금 변동을 숫자로 비교한다.
  - 운영 메모: `.dlq` 토픽 메시지 수가 곧 장애 알람 신호 → kafka-ui(8090)에서 감시.

### 실험 2 트러블슈팅 (마주친 에러들)

DLQ 검증하면서 막혔던 것들 기록. 순서대로 4번 막혔다.

**① 컨슈머가 통째로 죽음**

```
event=kafka_consumer_loop_crashed  topic=transfer.settlement.requested
json.decoder.JSONDecodeError: Unexpected UTF-8 BOM (decode using utf-8-sig): line 1 column 1
```
테스트 메시지를 PowerShell 파이프로 넣었더니 앞에 UTF-8 BOM이 붙었다.
역직렬화를 `AIOKafkaConsumer(value_deserializer=...)`에 맡겨놨더니, 깨진 메시지가
`async for msg in c` 이터레이션에서 터지면서 재시도/DLQ 로직을 안 거치고 `_loop` 자체가
크래시 → 토픽 컨슈머 영구 정지(LAG 무한 누적).
→ `value_deserializer` 빼고 역직렬화를 `_loop` 안 `try`로 옮김. `utf-8-sig`로 BOM 허용,
파싱 실패도 DLQ로 보내고 다음 메시지 진행하게 함. 이제 깨진 메시지 와도 컨슈머 안 죽음.

**② 고치는 중에 엉뚱한 TypeError + 메시지 유실**

```
kafka_handler_retry  error="TypeError: byte indices must be integers or slices, not str"
kafka_send_failed    error="Object of type bytes is not JSON serializable"
kafka_dlq_publish_failed
```
①을 고치는 도중 DLQ로도 안 가고 메시지가 사라짐. uvicorn 핫리로드가 파일 2개 중
1개만 저장된 순간을 리로드한 게 원인. `value_deserializer`는 이미 뺐는데 핸들러는 아직
`handler(msg.value)`(=bytes) 부르던 옛 코드라 bytes에 `["transfer_id"]` → TypeError.
DLQ도 옛 시그니처라 bytes 직렬화하다 실패 → offset만 커밋돼 유실.
→ 편집 다 끝내고 `docker compose restart`로 한 번에 배포하니 해결. 핫리로드 환경에선
여러 파일 만질 때 중간 저장 상태가 잡힌다는 거 기억할 것.

**③ 테스트 메시지가 깨져서 검증 자체가 안 됨**

```
console-producer 출력: {transfer_id:      ← 따옴표가 날아감
```
`docker exec ... sh -c 'echo "{\"transfer_id\":888888}" | ...'` 로 넣었더니 쉘
이스케이프가 깨져 JSON이 망가졌다. PowerShell→docker exec→sh 3중 쉘 거치면서 `\"`가 소실됨.
→ 쉘 echo 말고 백엔드 컨테이너 안에서 실제 `send_event`로 발행하니 깨끗하게 들어감.

**④ DLQ 경로 정상 동작 확인**

```
kafka_handler_retry attempt=1 error="KeyError: 'from_account_no'"  06:44:49
kafka_handler_retry attempt=2 ...                                  06:44:50  (+1s)
kafka_handler_retry attempt=3 ...                                  06:44:52  (+2s)
kafka_handler_dlq   offset=1                                       06:44:52
→ .dlq 토픽에 원본+에러 격리, 컨슈머 LAG=0 생존
```
재시도 backoff(1s·2s), DLQ 격리, 컨슈머 생존 전부 의도대로. 손실/중복 0.

DLQ 코드 자체는 금방 짰는데 동작 증명하는 과정에서 ①②③ 처럼 약점이 더 나왔다.

---

## 실험 3 — settlement 파이프라인 부하 (burst-drain)  ✅ 완료

- **문제**: 컨슈머가 초당 몇 건까지 빼는지, lag가 쌓였다 빠지는 데 얼마 걸리는지 숫자로 모름.
- **방식 선택**: 이체 HTTP 엔드포인트를 k6로 때리려면 JWT 인증 + 잔액 있는 계좌 + 잔액 고갈
  문제가 얽혀 1000 VU 지속이 비현실적. 그래서 카프카 파이프라인만 분리 측정 —
  settlement 토픽에 100건을 한꺼번에 넣고(burst) 컨슈머가 다 빼는(drain) 시간을 잼.
  (HTTP-레이어 부하는 인증/잔액 하네스 필요해서 별도 과제로 미룸.)
- **테스트 방법** (재현용, 커밋 안 함):
  - 백엔드 컨테이너 안에서 `send_event`로 fake 메시지 100건 발행.
    `transfer_id=9000000+i`(존재 안 함), `customer_no=999999`, `settlement_type=KFTC_SMALL`.
  - `kafka-consumer-groups --describe`를 3초 간격 폴링해 lag 곡선 + drain 시간 측정.
  - 끝나고 `DELETE FROM "NOTIFICATION" WHERE "REFERENCE_ID" BETWEEN 9000000 AND 9000099`로 정리.

- **결과**:

  | 항목 | 값 |
  |---|---|
  | burst 발행 | 100건 / 1.26초 |
  | drain 곡선 | current 65→86→102, lag 37→16→0 (3초 간격 샘플) |
  | drain 완료 | ~29초 (폴링 시작이 약간 늦어 실측 peak lag=37, 실제 peak ≈ 98) |
  | **처리량** | **~3.3 msg/s** |
  | 손실 / 중복 / DLQ | 0 / 0 / 0 |
  | 데이터 오염 | 0 (TRANSFER 0건, NOTIFICATION 100건 생성→삭제) |

- **병목 분석**: 처리량 ~3.3/s는 우연이 아니라 구조적 천장.
  - `KFTC_SMALL` 핸들러가 `asyncio.sleep(100~500ms)` (평균 ~300ms) → 1/0.3s ≈ 3.3/s.
  - 컨슈머 루프가 `async for msg in c: await handler` 라 **한 건 끝나야 다음** (순차).
  - 토픽 파티션 1개 → 컨슈머 늘려도 1개만 일함.
  - 셋이 겹쳐서 ~3.3/s에 묶임. 예측(1/평균지연)과 실측이 거의 일치.

- **결론 / 다음**:
  - 손실·중복 없이 안정적으로 빠지지만 처리량이 낮음. 원인은 단일 파티션 + 순차 처리.
  - 올리는 법 3가지: ① 파티션 늘리고 컨슈머 인스턴스 늘림 ② 핸들러를 동시 dispatch(단,
    실험2의 순차 commit·순서보장과 trade-off) ③ 인공 sleep 제거(시뮬이라 유지).
  - ①을 **실험 5(파티션 A/B)** 에서 실제로 적용해 처리량 before/after 비교.

---

## 실험 4 — Chaos (broker / consumer kill)

- **문제**: 장애 시 메시지가 사라지거나 중복되는지 검증 안 됨.
- **변경**: 부하 도중 `docker kill bank-portfolio-kafka` → 30초 후 `docker start`. 컨슈머 kill 로 리밸런싱도 유발.
- **측정**: 다운 동안 발생한 이체가 복구 후 모두 처리되는지 / 중복 0 / 누락 0.
- **결과 (before → after)**:
  - before(outbox 없음): _(채울 것 — 손실 건수 예상)_
  - after(outbox 적용): _(채울 것)_
- **결론 / 다음**: _(채울 것)_

---

## 실험 5 — acks·파티션 A/B 비교

- **문제**: 설정값을 감으로 정함. 안정성 vs 성능 트레이드오프를 숫자로 모름.
- **변경**: 같은 부하에서 설정만 바꿔 측정 (guide 11.3 표 구조).
- **결과 (before → after)**: _(채울 것)_

  | 실험 | 설정 | P99 | 한계 VU | 손실 |
  |---|---|---|---|---|
  | A | acks=1, 파티션 1 | — | — | — |
  | B | acks=all, 파티션 1 | — | — | — |
  | C | acks=all, 파티션 4, 컨슈머 4 | — | — | — |

- **결론 / 다음**: _(어떤 설정을 최종 채택했고 왜)_
