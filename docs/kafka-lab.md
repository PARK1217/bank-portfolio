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
| 4 | Chaos — broker/consumer kill | ✅ 완료 | 컨슈머 SIGKILL→50/50 손실0 중복0, broker kill→graceful degrade+복구, 멱등가드 skip 실증. docker kill은 restart정책 안 탐 |
| 처리량 개선 | 파티션·컨슈머 늘려 throughput 올리기 | 🟨 진행중 | 컨슈머4로 3.3→6.9 msg/s(2배). replica 2대는 +15%뿐=공유병목(~7-8/s) 존재. 1차 측정법(lag폴링) 틀려서 정정함 |

> 상태: ⬜ 예정 / 🟨 진행중 / ✅ 완료
> 실험을 체크리스트로 "완료"치는 게 목적이 아님 — 지표 하나 잡고 올리려 뭘 시도했는지가 핵심.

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

## 실험 4 — Chaos (broker / consumer kill)  ✅ 완료

장애를 일부러 내고 손실/중복이 생기는지 봄. 3개로 나눠서 진행.

### 4A — 컨슈머 SIGKILL (drain 중)

settlement에 fake 50건(ref 9100000~9100049) 발행 → lag 27까지 빠졌을 때
`docker kill bank-portfolio-backend`(처리 중 강제 종료). 각 성공 처리가 NOTIFICATION을
ref_id로 남기므로, 끝나고 `distinct ref_id`(=손실 체크) vs `total rows`(=중복 체크) 집계.

```
kill 시점: current=126 logEnd=153 LAG=27   ← 27건 미처리
다운 동안:  current=126 logEnd=153 LAG=27   (90초간 그대로 = 카프카가 안전 보관)
복구 후:    current=153 logEnd=153 LAG=0    ← 마지막 커밋 지점부터 재개, 전부 처리
집계: distinct_ids=50 / total_rows=50
```
→ **손실 0**(50개 다 처리), **중복 0**(각 1건). 컨슈머 죽은 동안 미처리분은 카프카에
남아있다가 복구 후 committed offset부터 재개. 수동 commit + 영속성 덕분.
(중복은 at-least-once라 원리상 가능하지만, kill이 메시지 경계에 떨어져 이번엔 0.
설령 났어도 4C 멱등 가드가 막음.)

**운영 메모**: `docker kill`은 exit 137이지만 `RestartCount=0` — `restart: unless-stopped`
정책이 안 탔다. `docker compose up -d backend`로 수동 복구함. (스크립트로 자동복구 짤 거면
`docker kill` 말고 헬스체크 기반 감시 필요.)

### 4B — broker SIGKILL (graceful degrade)

```
docker kill bank-portfolio-kafka → broker exited
다운 중 send_event() → False  (KafkaConnectionError 잡고 graceful 반환)
backend 상태 → running         (broker 죽어도 앱은 안 죽음)
docker compose up -d kafka → 30초 후 healthy
복구 후 send_event() → True, 컨슈머 재연결(lag 0), fresh 메시지 정상 처리
```
→ broker가 죽어도 앱 전체는 유지(graceful degrade), 복구하면 컨슈머 6개 자동 재연결.

### 4C — 멱등 가드 실증 (이미 SETTLED된 이체 재전달)

```
이미 SETTLED인 transfer_id=33에 settlement 메시지 발행
→ log: settlement_already_terminal_skip transfer_id=33
→ inter_bank_settled / reversed 없음 = 자금 변동 0
```
→ 재전달돼도 이미 종결된 이체는 skip. 실험2에서 우려한 "SETTLED 이체가 REVERSE되는
자금복원 버그"가 가드로 막힌다는 걸 실제로 확인.

### 정리

- 손실 0 / 중복 0 / 앱 생존 / 자동 재연결 / 멱등 가드 동작 전부 확인.
- 한계: broker가 RF=1, 1대뿐이라 **broker 디스크 자체가 깨지면** 토픽 손실(이번 테스트는
  프로세스만 죽이고 볼륨은 살림). 진짜 무손실은 RF≥3 필요 → 실험 P3(broker 3대).
- 데이터 오염 0 (테스트 NOTIFICATION 생성분 전부 정리).

---

## 처리량 개선 로그 (지표: settlement msg/s)

실험3의 3.3 msg/s를 올려보려고 한 시도들. 여러 번 헛다리 짚고 측정 방법까지 갈아엎었다.
시간순으로 그대로 둔다.

### 1차 시도와 잘못된 결론 (측정 방법이 틀렸음)

처음엔 burst 100건 넣고 `kafka-consumer-groups --describe`로 lag가 0 될 때까지
폴링해서 drain 시간으로 throughput을 쟀다. 나온 값:

| 구성 | 1차 측정값 |
|---|---|
| 파티션4, 컨슈머1 | 2.18 msg/s |
| 파티션4, 컨슈머4 | 5.29 msg/s |
| 파티션8, 컨슈머8 | 4.85 msg/s |

이걸로 "컨슈머 늘려도 ~5에서 plateau, 단일 프로세스가 천장"이라고 결론냈다. **틀렸다.**
- 검증하려고 임시 backend2를 같은 그룹에 띄워 2프로세스로 측정했더니 3.26 msg/s —
  1대(3.4)와 같음. "프로세스가 천장"이면 2배 나야 하는데 안 났다 → 가설 반증.
- 이상해서 로그 타임스탬프(`inter_bank_settled` 시각)를 직접 보니 처리가 직렬이 아니라
  **동시**였다(40~180ms 간격으로 여러 건). 즉 실제 처리량은 측정값보다 훨씬 높았음.
- 원인: `kafka-consumer-groups --describe` CLI 호출 한 번이 1~2초 걸린다. "2초마다 폴링"이
  실제론 3~4초였고, drain 시간이 부풀려져 throughput이 깎였다. **측정 도구가 병목이었음.**

### 측정 방법 교체 + 신뢰값

lag 폴링 버리고, 로그의 처리 타임스탬프 first→last 간격으로 rate를 쟀다. 샘플도 100→500으로
키워 random 지연(100~500ms) 편차를 평균화.

| 구성 | 신뢰 측정값 | vs baseline |
|---|---|---|
| 컨슈머1 (baseline) | 3.3 msg/s | — |
| 컨슈머4 (1대, 500샘플) | **6.9 msg/s** | 2.1배 |
| 컨슈머8 (backend 2대) | 7.9 msg/s | +15% |

### 결론 (정정본)

- **컨슈머1→4 (in-process concurrency)는 진짜 ~2배** 효과 있음(3.3→6.9). 핸들러가
  `await asyncio.sleep`이라 4개 loop의 sleep이 겹쳐 빨라짐. → `concurrency=4` 채택.
- **backend 2대(replica)는 +15%뿐, 선형 2배 아님.** 프로세스를 늘려도 안 깨지는
  ~7-8 msg/s **공유 병목**이 따로 있다는 뜻. 처음 생각한 "단일 프로세스 천장"은 반증됨.
- 그 공유 병목이 정확히 뭔지는 아직 못 박음. 후보: DB commit/WAL fsync(Docker-Windows
  볼륨 fsync가 느림), 키 분배 쏠림(파티션 불균등 → 일부 컨슈머만 바쁨). 확정하려면
  메시지별 wall-clock 프로파일링 필요. → 다음 후보.
- 측정값 신뢰 주의: 100샘플 단일 run은 3.7~7.9를 널뛴다(random 5배 지연 + 작은 샘플 +
  sticky 파티셔너). 설정 비교는 큰 샘플 + 여러 run 평균이어야 의미 있음.

### 곁다리로 확인한 것들

- 파티션만 1→4 늘리고 컨슈머 1개면 효과 없음. 4파티션 전부 한 컨슈머에 할당, 순차 처리.
  파티션은 자리만 만들 뿐 채울 컨슈머가 있어야 함.
- 컨슈머 N개 순차 기동은 N번 리밸런스를 부른다("Heartbeat failed ... rebalancing").
  Stable 되기 전 측정하면 더 느리게 나옴 → 항상 그룹 STATE=Stable 확인 후 측정.
- key=None(round-robin)이 keyed보다 오히려 느렸음 — aiokafka 기본 파티셔너가 sticky라
  배치를 한 파티션에 몰아 보냄.
- DB는 병목 아님: TRANSACTION 44행이라 UPDATE가 seq scan이어도 0.1ms. 풀도 max_size=10.
- 재현 주의: concurrency 효과 보려면 토픽 파티션 ≥ concurrency. auto-create는 1파티션이라
  `--alter --partitions N` 수동 필요(안 하면 컨슈머만 늘고 1개만 일함).
- 손실/중복/DLQ: 모든 시도에서 0 (실험2 안전 로직 유지).

### raw 카프카 천장 측정 — 공유 병목이 카프카가 아님을 확정

7-8 msg/s 공유 병목이 카프카인지 우리 핸들러인지 못 박았던 걸(위 결론) 가르려고,
앱을 거치지 않고 카프카 내장 도구(`kafka-producer-perf-test` / `kafka-consumer-perf-test`)로
브로커 자체의 raw 천장을 따로 쟀다. 같은 브로커(단일·RF1·Docker on Windows/WSL2).

| 측정 | 조건 | 처리량 |
|---|---|---|
| producer | 1KB · 파티션1 · 기본배치 · acks=all (우리 settlement 토픽과 동일 토폴로지) | **6,544 msg/s** (6.4 MB/s) |
| producer | 1KB · 파티션4 · batch64K+linger10+lz4 · acks=all | 26,874 msg/s (26 MB/s) |
| producer | 300B · 파티션4 · 최적화 (우리 payload 크기 근접) | 53,149 msg/s |
| consumer | 300B · 파티션4 소비 | **42,450 msg/s** (fetch만 165,661 msg/s) |

- **결론: 병목은 100% 우리 컨슈머 핸들러.** 우리 토픽과 똑같은 파티션1·acks=all에서도
  카프카는 producer 6,544 / consumer 42,450 msg/s를 뚫는다. 우리 파이프라인은 ~7 msg/s →
  카프카는 우리가 쓰는 양의 ~6,000배를 처리. 카프카·네트워크·디스크는 무관, 핸들러 안의
  `asyncio.sleep(100~500ms)` + DB commit이 천장이다. "공유 병목 후보=DB fsync/키쏠림"
  중 카프카 인프라 선은 여기서 제외됨 → 다음 프로파일링은 핸들러 내부만 보면 됨.
- 곁가지: 우리 [1KB·acks=all] 6,544가 강사님 샘플 33,311보다 낮은 건 단일 브로커 +
  Windows/WSL2 볼륨 fsync 탓(강사님은 맥·브로커3). 결론(우리 7 msg/s와 3~4자릿수 차)엔 무관.
- 재현: `docker exec bank-portfolio-kafka /opt/kafka/bin/kafka-producer-perf-test.sh
  --topic perf-1p --num-records 100000 --record-size 1024 --throughput -1
  --producer-props bootstrap.servers=localhost:9092 acks=all`. 끝나고 perf-* 토픽 삭제.
