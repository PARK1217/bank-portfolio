# 카프카 실험 기록 (Lab Notebook)

> 개념·구조 설명은 [`kafka-guide.md`](./kafka-guide.md) 에 있다. 이 파일은
> **"내가 실제로 뭘 바꿨고, 측정했더니 어떻게 됐나"** 의 로그다. 작업할 때마다 한 줄씩 채운다.
> 각 실험은 **문제 → 가설 → 변경 → 측정 → 결과(before→after) → 결론** 순서로 적는다.

---

## 진행 현황 한눈에

| # | 실험 | 상태 | 핵심 결과 (한 줄) |
|---|---|---|---|
| 1 | Kafka UI 도입 (lag 가시화) | ✅ 완료 | localhost:8090 에서 토픽 6 / 컨슈머그룹 6 / lag 0 실시간 확인. 파티션1·RF1 약점 눈으로 확인됨 |
| 2 | 멱등 producer + 수동 commit + DLQ | ⬜ 예정 | — |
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

## 실험 2 — 멱등 producer + 수동 commit + DLQ

- **문제**: 핸들러가 도중에 죽으면 중복 처리(이중 정산) 또는 누락 가능. 실패 메시지가 어디 갔는지 모름.
- **가설**: `enable_idempotence=True` + `auto_commit=False`(성공 후 수동 commit) + 실패 시 DLQ 발행 → 무중복 + 무손실.
- **변경**: `kafka.py` producer/consumer 설정 수정 (guide 12.3 코드 참고) + `<topic>.dlq` 토픽.
- **측정**: 실험 4(chaos)에서 같은 메시지 2번 처리됐는지 / DLQ 적재 수 확인.
- **결과 (before → after)**:
  - before: auto_commit=True, idempotence 꺼짐, DLQ 없음.
  - after: _(채울 것 — 중복률 / 누락률 / DLQ 건수)_
- **결론 / 다음**: _(채울 것)_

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
