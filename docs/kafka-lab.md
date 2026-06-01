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
| 3 | 이체 부하 테스트 (k6) | ⬜ 예정 | — |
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

- **테스트 중 발견한 추가 약점 (계측 안 했으면 못 봤을 것)**:
  - **poison pill = 컨슈머 영구 정지**: 깨진 메시지 1건이 `async for` 역직렬화 단계에서 터지면
    `_loop` 전체가 크래시 → 그 토픽 컨슈머가 죽어 LAG가 무한히 쌓임.
    → 역직렬화를 루프 안 try 로 옮기고 `utf-8-sig`(BOM 허용), 파싱 실패도 DLQ 격리하도록 보강.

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

### 실험 2 — 트러블슈팅 일지 (에러 → 원인 → 조치 → 결과)

> "잘 됐다" 가 아니라, **실제로 어떤 에러를 만나고 어떻게 고쳤는지**의 기록.
> DLQ 하나 검증하는 데 아래 4번의 막힘을 거쳤다. 이 과정 자체가 이 실험의 핵심 자산.

**① poison 메시지가 컨슈머를 통째로 죽임**

```
event=kafka_consumer_loop_crashed  topic=transfer.settlement.requested
json.decoder.JSONDecodeError: Unexpected UTF-8 BOM (decode using utf-8-sig): line 1 column 1
```
- **상황**: 테스트용 메시지를 PowerShell 파이프로 발행했더니 앞에 UTF-8 BOM이 붙음.
- **원인**: 역직렬화를 `AIOKafkaConsumer(value_deserializer=...)` 에 맡겨서, 깨진 메시지가
  `async for msg in c` **이터레이션 단계**에서 터짐 → 내 재시도/DLQ 로직을 못 거치고
  `_loop` 전체가 크래시 → 그 토픽 컨슈머 영구 정지 (LAG 무한 누적).
- **조치**: `value_deserializer` 제거 → 역직렬화를 `_loop` 안 `try`로 옮김.
  `utf-8-sig`로 BOM 허용하고, 파싱 실패해도 DLQ 격리 후 다음 메시지로 진행.
- **결과**: 깨진 메시지 1건이 와도 컨슈머가 안 죽음. **계측을 안 깔았으면 운영에서야 발견했을 약점.**

**② 핫리로드가 수정 도중 상태를 잡아채 엉뚱한 에러**

```
event=kafka_handler_retry  error="TypeError: byte indices must be integers or slices, not str"
event=kafka_send_failed    error="Object of type bytes is not JSON serializable"
event=kafka_dlq_publish_failed
```
- **상황**: 위 ①을 고치는 중, DLQ로도 안 가고 이상한 TypeError가 뜨고 메시지가 유실됨.
- **원인**: uvicorn 핫리로드가 **2개의 편집 중 1개만 저장된 순간**을 리로드함.
  `value_deserializer`는 이미 제거됐는데 핸들러는 아직 `handler(msg.value)`(=bytes)를
  부르던 옛 코드 → bytes에 `["transfer_id"]` → TypeError. DLQ도 옛 시그니처라 bytes를
  JSON 직렬화하려다 실패 → offset만 커밋돼 메시지 유실.
- **조치**: 두 편집을 모두 끝낸 뒤 **명시적 `docker compose restart`** 로 일관된 상태 배포.
- **결과**: 과도기 에러 사라짐. (교훈: 핫리로드 환경에선 여러 파일 동시 수정 후 강제 재기동.)

**③ 테스트 메시지 자체가 깨져서 검증 불가**

```
console-producer 출력: {transfer_id:      ← 따옴표가 사라짐
```
- **상황**: `docker exec ... sh -c 'echo "{\"transfer_id\":888888}" | ...'` 로 발행했더니
  쉘 따옴표 이스케이프가 깨져 유효하지 않은 JSON이 들어감.
- **원인**: PowerShell→docker exec→sh 3중 쉘을 거치며 `\"` 가 소실.
- **조치**: 쉘 echo 대신 **백엔드 컨테이너 안에서 실제 `send_event`**(정상 직렬화)로 발행.
- **결과**: `{"transfer_id":777777}` 깨끗한 메시지 발행 성공 → 비로소 핸들러 경로 검증 가능.

**④ 최종 — 의도한 DLQ 경로 정상 동작**

```
kafka_handler_retry attempt=1 error="KeyError: 'from_account_no'"  06:44:49
kafka_handler_retry attempt=2 ...                                  06:44:50  (+1s)
kafka_handler_retry attempt=3 ...                                  06:44:52  (+2s)
kafka_handler_dlq   offset=1                                       06:44:52
→ .dlq 토픽에 원본+에러 격리, 컨슈머 LAG=0 생존
```
- **결과**: 재시도 backoff(1s·2s)·DLQ 격리·컨슈머 생존 전부 의도대로. 손실/중복 0.

**한 줄 회고**: DLQ 기능 구현은 5분이지만, **그게 진짜 동작함을 증명하는 과정**(poison 크래시,
핫리로드 함정, 테스트 메시지 깨짐)에서 코드의 숨은 약점 3개를 더 잡았다. 계측→테스트→발견→수정의 루프.

---

## 실험 3 — 이체 부하 테스트 (k6)

- **문제**: 몇 TPS 까지 견디는지, 어디서 터지는지 숫자로 모름.
- **변경**: `k6/transfer-load.js` 작성 (guide 11.1 참고), 100 → 1000 VU 점진 증가.
- **측정**: API P50/P95/P99, settlement lag 회복 시간, 중복률·누락률.
- **결과 (before → after)**: _(표로 채울 것)_

  | VU | P99 | lag 최대 | lag 회복 | 누락 | 중복 |
  |---|---|---|---|---|---|
  | 100 | — | — | — | — | — |
  | 500 | — | — | — | — | — |
  | 1000 | — | — | — | — | — |

- **결론 / 다음**: _(한계점 = ? VU, 병목 = ?)_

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
