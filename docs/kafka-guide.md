# 카프카(Kafka) 처음부터 끝까지 — 우리 프로젝트 기준

> 카프카가 뭔지 0부터 설명하고, 우리 코드가 어떻게 쓰고 있고, 뭐가 부족한지,
> 어떻게 **모니터링·테스트·튜닝**할지까지 한 번에.

---

## 목차

1. [카프카가 뭐냐 (식당 비유)](#1-카프카가-뭐냐-식당-비유)
2. [그림으로 보는 우리 카프카 구조](#2-그림으로-보는-우리-카프카-구조)
3. [왜 카프카를 쓰는데?](#3-왜-카프카를-쓰는데)
4. [우리 프로젝트의 카프카 구조 (코드 매핑)](#4-우리-프로젝트의-카프카-구조-코드-매핑)
5. ["잘 돌아간다" 가 왜 부족한가](#5-잘-돌아간다-가-왜-부족한가)
6. [우리 코드의 구체적 약점](#6-우리-코드의-구체적-약점)
7. [acks 설정 — 성능과 안정성의 트레이드오프](#7-acks-설정--성능과-안정성의-트레이드오프)
8. [리밸런싱과 순서 유지의 함정](#8-리밸런싱과-순서-유지의-함정)
9. [모니터링 — 어떤 지표를 봐야 하는가](#9-모니터링--어떤-지표를-봐야-하는가)
10. [10만 트래픽이 오면 어디부터 터질까](#10-10만-트래픽이-오면-어디부터-터질까)
11. [테스트 시나리오 — 진짜 잘 도는지 검증](#11-테스트-시나리오--진짜-잘-도는지-검증)
12. [설정값 튜닝 가이드](#12-설정값-튜닝-가이드)
13. [개선 로드맵 (포트폴리오·면접 관점)](#13-개선-로드맵-포트폴리오면접-관점)
14. [발표용 한 줄 스토리](#14-발표용-한-줄-스토리)
15. [더 공부할 거리](#15-더-공부할-거리-선택)
- [부록: 용어 사전](#부록-용어-사전)

> **실험 기록(도입 → 변경 → 결과)** 은 별도 파일로 분리했다 → [`kafka-lab.md`](./kafka-lab.md)
> 이 문서는 개념·구조 레퍼런스, lab 파일은 실제 작업 로그.

---

## 1. 카프카가 뭐냐 (식당 비유)

### 동기 방식 — 카프카 없는 세상

손님(A)이 식당에서 햄버거를 주문한다고 해보자.

```
손님 → "햄버거 주세요" → 주방장
손님 ← (5분 기다림) ← 주방장이 햄버거 만듦
손님 ← "여기 햄버거요" ← 주방장
```

손님은 햄버거 나올 때까지 **그 자리에서 못 움직임**. 주방장이 바쁘면 손님도 같이 멈춤.

코드로 치면 이게 그냥 함수 호출:
```python
result = make_burger()  # 5분 기다림
```

### 비동기 방식 — 카프카가 있는 세상

```
손님 → "햄버거 주문" → 주문대(=Kafka)
손님 → 자리로 돌아가서 다른 일 함

주방장 → 주문대에서 주문서 꺼냄 → 햄버거 만들기 시작
주방장 → 다 만들면 "픽업 완료" 종 침
```

손님은 주문만 던지고 **자기 할 일 함**. 주방장은 자기 페이스대로 일함. 둘이 서로 안 기다림.

코드로 치면:
```python
send_event("burger_order", {"menu": "치즈버거"})  # 즉시 리턴
# 손님은 다른 일 함
# 주방장(consumer)은 백그라운드에서 알아서 처리
```

### 핵심 용어 4개

| 용어 | 식당 비유 | 진짜 뜻 |
|---|---|---|
| **Producer** (프로듀서) | 손님 (주문 넣는 사람) | 메시지 보내는 코드 |
| **Consumer** (컨슈머) | 주방장 (주문 처리하는 사람) | 메시지 받아서 처리하는 코드 |
| **Topic** (토픽) | "햄버거 주문대", "음료 주문대" 같은 게시판 이름 | 메시지 종류별 통로 |
| **Broker** (브로커) | 주문대 시스템 자체 | 메시지를 보관하고 전달하는 카프카 서버 |

---

## 2. 그림으로 보는 우리 카프카 구조

### 2.1 가장 단순한 구조 (개념도)

```
┌──────────┐    publish     ┌──────────────────────────┐    poll      ┌──────────┐
│ Producer │ ─────────────▶ │  Broker (= Kafka 서버)    │ ───────────▶ │ Consumer │
│ (코드 A) │                │                          │              │ (코드 B) │
└──────────┘                │  Topic: burger_order      │              └──────────┘
                            │  ┌────────────────────┐  │
                            │  │ Partition 0: [m,m,m]│  │  (메시지가 줄 서 있음)
                            │  │ Partition 1: [m,m]  │  │
                            │  └────────────────────┘  │
                            └──────────────────────────┘
```

핵심: **Producer 와 Consumer 는 서로를 모름**. 둘 다 Broker 와만 대화한다.
이게 카프카의 첫 번째 가치 — **시스템 디커플링**.

### 2.2 우리 프로젝트 전체 구조

```
                          ┌────────────────────────────────────────────────────────┐
                          │              Kafka Broker (KRaft, 1대)                  │
                          │              container: bank-portfolio-kafka            │
                          │                                                        │
   ┌─────────────────┐    │   Topic: transfer.settlement.requested                  │
   │ Transfer API    │────┼──▶ ┌──────────────────────────────────┐                 │
   │ (이체 INIT)      │    │   └──────────────┬───────────────────┘                 │
   └─────────────────┘    │                  │                                      │
                          │                  ▼                                      │
                          │       ┌──────────────────────┐                          │
                          │       │ Settlement Consumer  │──▶ DB UPDATE (SETTLED)   │
                          │       └──────────────────────┘                          │
                          │                                                        │
   ┌─────────────────┐    │   Topic: fds.transaction.detected                       │
   │ Transfer 완료    │────┼──▶ ┌──────────────────────────────────┐                 │
   └─────────────────┘    │   └──────────────┬───────────────────┘                 │
                          │                  ▼                                      │
                          │       ┌──────────────────────┐                          │
                          │       │ FDS Consumer         │──▶ 룰+ML+LLM 평가         │
                          │       └──────────────────────┘                          │
                          │                                                        │
   ┌─────────────────┐    │   Topic: chatbot.llm.calls                              │
   │ Chatbot LLM     │────┼──▶ ┌──────────────────────────────────┐                 │
   └─────────────────┘    │   └──────────────┬───────────────────┘                 │
                          │                  ▼                                      │
                          │       ┌──────────────────────┐                          │
                          │       │ LLM Log Consumer     │──▶ AI_LLM_CALL_LOG INSERT │
                          │       └──────────────────────┘                          │
                          │                                                        │
                          │   Topic: transfer.account.verify.requested              │
                          │   Topic: transfer.account.verify.replies (request-reply)│
                          │   Topic: chatbot.rag.evaluations                        │
                          └────────────────────────────────────────────────────────┘
```

**현재 한계가 그림으로 보이는 것**: broker 1대, 컨슈머도 토픽당 1개. 어디든 죽으면 단일 장애점(SPOF).

### 2.3 이체 메시지 한 건의 여정

가장 자주 흐르는 케이스 — 타행 이체:

```
[1] 사용자: 100만원 타행 이체 클릭
            │
            ▼
[2] Transfer API
    ├─ DB: INSERT TRANSFER (status=INIT)         ← DB 트랜잭션 commit
    └─ Kafka: send_event("settlement.requested", {transfer_id, amount})
            │
            │   ※ 여기서 카프카 다운이면 → False 리턴, 메시지 사라짐 (현재 버그)
            ▼
[3] Broker: transfer.settlement.requested 토픽에 적재 (디스크에 영속 저장)
            │
            ▼
[4] Settlement Consumer: poll 로 메시지 가져옴
            │
            ▼
[5] Handler: 100~500ms 대기 (외부 은행 시뮬)
            │
            ▼
[6] Handler: DB UPDATE TRANSFER.status=SETTLED
            │
            ▼
[7] Offset commit (= "여기까지 읽었어요" 카프카에 알림)
            │
            │   ※ 6과 7 사이에 죽으면 → 재시작 시 같은 메시지 또 받음 (중복 처리)
            ▼
[8] (선택) Notification 토픽으로 이어서 발행 → 푸시 알림 등
```

**중복·누락이 끼어들 수 있는 지점이 그림으로 보임**:
- [2]→[3]: 카프카 다운 시 메시지 사라짐 (누락)
- [6]→[7]: 핸들러 성공했는데 commit 전에 죽으면 중복
- [3]→[4]: broker 디스크 깨지면 손실 (replication factor 1)

이 그림이 **8장(리밸런싱·순서)·11장(테스트 시나리오)** 의 모든 케이스의 출발점이다.

### 2.4 DLQ 갈림길 (실험 2 적용 후 — docs/kafka-lab.md)

실험 2에서 컨슈머 처리 흐름에 갈림길이 생겼다. 전엔 처리하면 카프카가 알아서
offset 도장을 찍었는데(auto_commit), 지금은 **성공해야 직접 커밋**하고 **실패하면 재시도→DLQ**로 보낸다.

```
                       메시지 1건 도착 (poll)
                              │
                              ▼
                        역직렬화 (utf-8-sig)
                       ┌──────┴───────┐
                  성공 │              │ 실패(깨진 메시지)
                       ▼              ▼
                  핸들러 처리      ┌────────────────┐
                 ┌────┴─────┐     │ .dlq 토픽으로   │
            성공 │          │ 실패 │ 격리 발행       │
                 ▼          ▼     └───────┬────────┘
            offset 커밋   3회 재시도        │
                 │       (1s→2s→4s)        │
                 │      ┌────┴─────┐       │
                 │ 성공 │          │ 실패  │
                 │      ▼          ▼       │
                 │  offset 커밋  ┌──────────────────┐
                 │              │ .dlq 토픽으로 격리 │
                 │              └────────┬─────────┘
                 │                       │
                 ▼                       ▼
              [끝]                  offset 커밋 → 다음 메시지
                                    (컨슈머 안 멈춤)
```

토픽 구조도 바뀐다 — 실패가 나는 토픽마다 짝꿍 DLQ 토픽이 생긴다 (auto-create, 첫 실패 때 자동 생성):

```
transfer.settlement.requested      →  transfer.settlement.requested.dlq
fds.transaction.detected           →  fds.transaction.detected.dlq
chatbot.llm.calls                  →  chatbot.llm.calls.dlq
...
```

DLQ에 쌓인 메시지 수 = "뭔가 처리 안 되고 있다" 는 신호. kafka-ui(8090)에서 `.dlq` 토픽만 보면 장애를 바로 감지한다.

---

## 3. 왜 카프카를 쓰는데?

**한 줄 요약**: 느리고/무겁고/실패해도 메인 흐름을 멈추면 안 되는 작업을 카프카로 넘긴다.
우리 프로젝트의 실제 3가지 사례:

| 사례 | 문제 | 카프카로 해결 |
|---|---|---|
| **타행 이체** | 다른 은행에 돈 가는 데 수 초~수 분, 그동안 화면 멈추면 안 됨 | "요청 접수" 먼저 응답, 실제 정산은 컨슈머가 백그라운드 처리 |
| **사기탐지(FDS)** | 거래마다 룰+ML+LLM 검사가 무거움, 이체 막으면 느림 | 이체 먼저 끝내고 "거래 있었음" 발행 → FDS 컨슈머가 나중에 평가 |
| **챗봇 LLM 로그** | 호출마다 DB INSERT 하면 챗봇 응답 느려짐 | "호출 했음" 만 발행 → 별도 컨슈머가 DB 적재 |

### 3.4 카프카만의 가치 4가지

"비동기" 한 단어로는 약하다. 면접에서 말할 카프카의 핵심 가치:

| 가치 | 뜻 | 우리 프로젝트에서 |
|---|---|---|
| **디커플링** | producer 와 consumer 가 서로 모름. 한쪽 바뀌어도 다른 쪽 안 건드림 | 챗봇은 LLM 로그 적재기가 누구든 신경 안 씀 |
| **버퍼링 (백프레셔)** | 트래픽 폭주 시 메시지가 토픽에 쌓여 있다가 컨슈머가 자기 페이스로 처리 | 이체 100건/초 폭주해도 컨슈머는 30건/초로 차분히 처리 |
| **영속성** | 메시지를 디스크에 저장 → 컨슈머가 죽었다 살아나도 못 본 메시지 다시 받을 수 있음 | FDS 컨슈머 5분 다운 → 그 사이 거래 재시작 후 모두 평가 |
| **재처리 가능** | offset 만 되돌리면 과거 메시지 다시 흘려보낼 수 있음 | FDS 모델 바꿨을 때 과거 1주일치 재평가 가능 |

### 3.5 다른 선택지는 왜 안 됐는데? (트레이드오프)

> **이 표가 곧 "카프카를 왜 도입했는가" 의 답이다.**
> 다른 도구의 "안 되는 점" 을 카프카가 해결해주기 때문에 고른 것.
> 그래서 "한계 → 카프카가 그래서 해주는 일 → 우리가 어디에 쓰는지" 를
> 한 줄로 나란히 읽을 수 있게 정리한다.

| 대안 | 그 도구의 한계 | 카프카가 대신 해주는 일 | 그래서 우리 프로젝트 어디에 |
|---|---|---|---|
| **그냥 sync HTTP 호출** | 호출 대상이 다운되면 메인 흐름까지 같이 죽음. 재시도·타임아웃을 직접 구현해야 함 | **비동기 디커플링** — producer 는 메시지만 던지고 즉시 응답. 받는 쪽이 죽어도 메인 흐름은 안 멈춤 | 이체 API 가 settlement 처리를 안 기다리고 "요청 접수" 바로 응답 |
| **Redis Pub/Sub** | 영속성 없음. 컨슈머가 죽어 있는 동안 온 메시지는 영원히 사라짐 (그 순간 듣고 있던 사람만 받음) | **디스크 영속성** — 메시지를 디스크에 저장. 컨슈머가 죽었다 살아나도 못 본 메시지부터 다시 처리 | FDS 컨슈머가 5분 죽었다 부활해도 그 사이 거래를 모두 평가 |
| **RabbitMQ** | 단건 처리·복잡한 라우팅엔 강하지만, 대량 로그성 트래픽엔 무겁고 "과거 메시지 재생" 이 어려움 | **대량 처리 + offset 재처리** — 토픽을 되감아 과거 메시지를 다시 흘려보낼 수 있음 | 챗봇 LLM 로그·RAG 평가 같은 대량 trace 적재, 모델 교체 시 과거분 재평가 |
| **DB 폴링** (테이블 계속 조회) | DB 부하 크고, 폴링 간격만큼 지연 발생. "새 거 있나?" 를 1초마다 묻는 낭비 | **push-pull 하이브리드** — 컨슈머가 능동적으로 가져가되, 메시지 도착 즉시 깨어남 (낭비 없이 즉시 반응) | 모든 백그라운드 처리 (settlement·FDS·로그) |

#### 정리하면 — 카프카를 고른 진짜 이유

3.4 의 4가지 가치(**비동기·영속성·대량 처리·재처리**)가 우리한테 **동시에** 필요했고,
이걸 한 번에 만족하는 게 카프카였다. (sync HTTP 는 영속성·재처리 부족, Redis 는 영속성·재처리 부족, RabbitMQ 는 대량·재처리 약함, DB 폴링은 비동기·대량 약함)

#### 그렇다고 카프카가 만능은 아니다 (역으로 안 쓴 곳)

"좋아 보여서 다 박았다" 가 아니라 **용도별로 갈라썼다** 가 한 단계 위 답변이다.

| 이런 경우엔 | 카프카 대신 | 왜 |
|---|---|---|
| 서비스 간 1:1 동기 호출 (계좌 검증 답을 꼭 받아야 함) | 사실 sync HTTP 도 후보 | 답을 기다려야 하는 구조면 카프카 request-reply 는 오히려 복잡 |
| 몇 초 안에 못 받으면 의미 없는 짧은 알림 | Redis Pub/Sub | 영속성 필요 없고 더 가벼움 |
| 복잡한 라우팅 룰이 있는 단건 작업 | RabbitMQ | 라우팅·우선순위 기능이 더 강함 |

> **면접 한 줄**: "비동기 + 영속성 + 대량 처리 + 재처리 4가지가 동시에 필요해서 카프카를 골랐고,
> 짧은 알림은 Redis, 동기 응답이 꼭 필요한 건 HTTP 로 남겨서 **용도별로 분리**했습니다."
> 이렇게 말할 수 있어야 "카프카 그냥 붙임" 이 아니라 "선택했음" 이 된다.

---

## 4. 우리 프로젝트의 카프카 구조 (코드 매핑)

### 4.1 인프라 (도커)
- `docker-compose.yml:121` 에 카프카 컨테이너 1개
- 이미지: `apache/kafka:3.7.0`
- **KRaft 모드**: 옛날 카프카는 Zookeeper 라는 별도 컴포넌트가 필요했는데, 3.x 부터는 카프카 혼자 다 함. 컨테이너 1개로 끝.
- 포트: `9092` (호스트에도 노출)
- 볼륨: `kafka_data` (디스크 영속)

### 4.2 코드 위치
- 래퍼: `backend/app/service/kafka.py` (producer/consumer 공통 함수)
- 라이프사이클: `backend/app/main.py:83-151` (앱 시작 시 producer/consumer 등록, 종료 시 정리)

### 4.3 토픽 7개 — 각각이 뭐 하는지

| 토픽 이름 | 누가 보냄 (Producer) | 누가 받음 (Consumer) | 무슨 일 |
|---|---|---|---|
| `transfer.settlement.requested` | 이체 API | settlement 핸들러 | "타행 이체 요청 들어왔음" → 100~500ms 후에 "완료" 처리 |
| `transfer.settlement.completed` | (아직 안 씀) | — | "이체 완료됨" 알림용 예약 토픽 |
| `transfer.account.verify.requested` | 이체 화면 | 외부 은행 시뮬레이터 | "이 계좌번호 예금주가 누구야?" 질문 |
| `transfer.account.verify.replies` | 외부 은행 시뮬레이터 | 원래 물어본 사람 | 위 질문의 답 |
| `fds.transaction.detected` | 이체 완료 후 | FDS 평가 컨슈머 | "이런 거래 있었음" → 사기 탐지 검사 |
| `chatbot.llm.calls` | 챗봇 | LLM 로그 적재기 | "이런 LLM 호출 했음" → DB에 기록 |
| `chatbot.rag.evaluations` | 챗봇 RAG | RAG 평가 적재기 | "이 답변 품질 점수 이거임" |

### 4.4 특이 패턴 — Request-Reply (계좌 검증)

대부분 토픽은 **던지고 잊어버림** (fire-and-forget) 인데, 계좌 검증만 다름.

이체 화면에서 "이 계좌번호의 예금주 이름 알려줘" 는 답이 와야 진행이 됨. 근데 답이 다른 토픽으로 오니까, 어떤 답이 누구 질문에 대한 답인지 매칭해야 함.

```
1. "ABC1234 예금주 누구?" 라는 질문에 correlation_id="xyz123" 붙임
2. 메모리 어딘가에 "xyz123 = 아직 답 기다리는 중" 저장
3. 외부 은행이 "xyz123 답은 '김철수'" 라고 reply 토픽으로 보냄
4. reply 컨슈머가 "xyz123" 찾아서 원래 자리로 답 전달
```

**correlation_id** 가 키 역할. 콜센터에서 "상담 번호 1234번 고객님" 부르는 거랑 같은 원리.

### 4.5 graceful degrade (자비로운 실패)

카프카 서버가 죽어 있으면? 우리 코드는 **앱이 죽지 않게** 처리함.
- `send_event` 가 그냥 `False` 리턴하고 로그만 남김 (`kafka.py:84-108`)
- 컨슈머 시작 실패해도 앱은 그냥 뜸

**왜?** 발표 데모 중에 카프카 꺼졌다고 은행 앱 전체가 죽으면 안 되니까.

**문제점?** "그냥 로그만 남기고 끝" 이라는 건 = **그 메시지는 영원히 사라짐**. 6장에서 자세히 다룰 큰 약점.

---

## 5. "잘 돌아간다" 가 왜 부족한가

지금 우리 카프카는 "데모에서 잘 돌아감" 까지는 왔는데, **실서비스 기준으로는 구멍이 많다**.

### 카프카 운영에서 늘 따져야 하는 4가지

엔지니어들이 메시지 시스템 볼 때 항상 묻는 질문:

1. **중복 처리**: 같은 메시지가 두 번 처리되면 어떻게 되나? (이중 송금되면 큰일)
2. **누락**: 메시지가 사라지면 어떻게 알고 복구하나?
3. **장애 감지**: 컨슈머가 죽어 있는 걸 어떻게 알아챌까?
4. **부하**: 트래픽이 10배 되면 어디부터 터지나?

지금 우리 코드는 이 네 개에 대해 거의 답이 없다. 하나씩 보자.

---

## 6. 우리 코드의 구체적 약점

### 약점 1: 메시지가 조용히 사라진다 (누락)

**현재 상황** (`backend/app/service/kafka.py:84`):
```python
async def send_event(topic, payload, key=None):
    if _producer is None:
        log.warning("kafka_send_skipped_no_producer")
        return False   # ← 이 False 를 누가 보고 있을까?
```

부르는 쪽 (`transfer.py:604`) 은 거의 반환값을 안 봄.

**실제로 일어나는 일**:
- 사용자가 100만원 타행 이체 누름
- DB에는 "이체 INIT" 으로 기록
- 카프카에 settlement 요청 보내려는 순간, 카프카가 마침 다운
- `send_event` 가 False 리턴, 로그 한 줄 남기고 끝
- → **이체는 영원히 INIT 상태**, 컨슈머가 처리할 일이 없음, 돈은 출금 처리 됐는데 입금 처리는 안 됨

**해결 방법: Outbox 패턴**

DB 트랜잭션 안에서 `OUTBOX` 라는 테이블에 메시지를 같이 INSERT 한다.
```sql
BEGIN;
INSERT INTO TRANSFER (...) VALUES (...);
INSERT INTO OUTBOX (topic, payload) VALUES ('transfer.settlement.requested', ...);
COMMIT;
```
- 카프카가 살아있든 죽었든 일단 DB에 안전하게 저장됨
- 별도 워커가 OUTBOX 를 읽어서 카프카로 보내고, 성공하면 행 삭제 (or 마킹)
- 카프카가 부활하면 자동으로 밀린 메시지가 처리됨

이게 카프카 운영의 **가장 기본적인 패턴**.

---

### 약점 2: 같은 메시지가 두 번 처리될 수 있다 (중복)

**현재 상황** (`kafka.py:129`):
```python
enable_auto_commit=True
```

이게 뭔 뜻이냐면 — 카프카에는 "내가 어디까지 읽었어요" 를 기록하는 **offset** 이 있다. `auto_commit=True` 는 이 offset 을 카프카가 알아서 주기적으로 저장해줌.

**문제**: 핸들러가 메시지 처리 도중에 죽으면?
- 카프카는 이미 "여기까지 읽음" 으로 기록해놨을 수 있음 → 메시지 손실
- 또는 아직 기록 안 했으면 → 재시작 후 같은 메시지 또 처리 → 중복

이체 settlement 가 두 번 처리되면 **돈이 두 번 빠짐**. 사기 거래 처리가 두 번 되면 **사용자 계정 두 번 잠김**.

**해결 방법 2가지를 같이 써야 함**:

1. **Producer 멱등성**: `enable_idempotence=True` 한 줄 추가. 카프카가 producer 단에서 중복 발행 막아줌.

2. **Consumer 멱등성**: 핸들러 자체가 "같은 메시지 두 번 와도 같은 결과" 가 되게 짠다. 예:
   ```python
   # 나쁜 코드
   balance -= 1000  # 두 번 오면 -2000

   # 좋은 코드
   if transfer.status == "INIT":
       transfer.status = "SETTLED"
       balance -= 1000
   # 두 번째 호출은 status 가 이미 SETTLED 라 그냥 skip
   ```

---

### 약점 3: 실패한 메시지가 어디 갔는지 모른다 (DLQ 부재)

**현재 상황** (`kafka.py:144`):
```python
async for msg in c:
    try:
        await handler(msg.value)
    except Exception:
        log.exception("kafka_handler_failed")  # ← 로그 한 줄로 끝
```

핸들러가 예외 던지면 → 로그 남기고 → 다음 메시지로 넘어감 → **실패한 메시지는 영영 처리 안 됨**.

FDS 평가 메시지 100개 중 1개에서 예외 났는데 아무도 모르면, 그 1개는 영원히 사기 탐지 안 됨.

**해결 방법: DLQ (Dead Letter Queue)**

"죽은 편지함" 이라는 뜻. 실패한 메시지를 별도 토픽에 모아둔다.

```
fds.transaction.detected           ← 정상 처리 토픽
fds.transaction.detected.dlq       ← 실패한 메시지 보관 토픽
```

- 핸들러 N번 재시도(예: 지수 backoff 1초→2초→4초)
- 그래도 실패하면 DLQ 토픽에 발행
- 관리자가 DLQ 모니터링 → 알람 → 원인 보고 수동 처리 or 재처리

---

### 약점 4: 컨슈머가 얼마나 밀렸는지 아무도 안 본다 (모니터링)

자세한 모니터링 지표는 9장에서 다룬다. 일단 약점만 짚으면:

- consumer lag 을 보는 곳이 어디에도 없음
- `send_event` False 카운터, handler 실패 카운터 모두 없음
- OpenTelemetry span 은 producer 쪽만 있음 → consumer 측은 깜깜이

---

### 약점 5: 백엔드 2대 띄우면 Request-Reply 가 깨진다

`account_verify` 의 correlation_id ↔ Future 맵이 **프로세스 메모리** (`kafka.py:170`).

백엔드 A, B 두 대 띄웠다고 가정:
1. A 가 "예금주 누구?" 질문 발행, A 메모리에 correlation_id 저장
2. 외부 은행이 reply 발행
3. reply 컨슈머가 라운드로빈으로 **B 에게 배달**
4. B 는 그 correlation_id 모름 → 답이 영원히 안 옴 → 사용자는 타임아웃

지금은 백엔드 1대라 안 터지는데, 스케일 아웃 순간 깨짐.

**해결 방법** (단계별):
- 단순: reply 토픽 group_id 를 인스턴스마다 다르게 (broadcast) → 모든 인스턴스가 모든 reply 를 받고 자기 correlation_id 만 처리
- 정석: Redis 에 correlation_id 저장 → 모든 인스턴스 공유

---

## 7. acks 설정 — 성능과 안정성의 트레이드오프

카프카에서 가장 중요하면서 가장 헷갈리는 설정이 **`acks`**.

### 7.1 acks 가 뭔지

Producer 가 "메시지 보냈어!" 했을 때, **어디까지 들어가야 성공으로 칠 건가** 를 정하는 옵션.

카프카는 같은 데이터를 여러 broker 에 복사 저장한다 (= **레플리카(replica)**).
- **Leader 레플리카**: 읽기/쓰기를 받는 주인공
- **Follower 레플리카**: leader 가 받은 걸 복사해두는 백업

그림으로 보면:

```
   Producer
      │
      ▼
   ┌─────────┐
   │ Leader  │ ← 쓰기는 항상 여기로
   │ Replica │
   └────┬────┘
        │ 복제
        ├──────────▶ ┌────────────┐
        │            │ Follower 1 │
        │            └────────────┘
        └──────────▶ ┌────────────┐
                     │ Follower 2 │
                     └────────────┘
```

### 7.2 세 가지 모드 비교

| 설정 | 누구까지 받으면 성공? | 속도 | 안전 | 손실 시나리오 |
|---|---|---|---|---|
| **`acks=0`** | 보내자마자 성공 처리 (확인 안 함) | 가장 빠름 | 가장 위험 | 네트워크 끊기면 그냥 사라짐 |
| **`acks=1`** | Leader 가 받았다고 답하면 성공 | 빠름 | 중간 | Leader 가 follower 에 복제 전에 죽으면 손실 |
| **`acks=all`** | Leader + 모든 in-sync follower 까지 받아야 성공 | 가장 느림 | 가장 안전 | (replication factor ≥ 2 일 때) 거의 손실 없음 |

### 7.3 우리 프로젝트는?

`kafka.py:63`:
```python
acks="all"
```

→ 가장 안전한 모드. 다만 **broker 가 1대뿐이고 replication factor 도 1** 이라 사실상 acks=1 과 같음. **follower 가 없어서 "모든 follower" 가 0명**. 진짜 안전을 보려면 broker 를 3대 이상으로 늘려야 함.

### 7.4 면접 답변 패턴

> "처음엔 acks=1 을 썼는데, 이체 같이 금전 손실이 발생할 수 있는 케이스는 acks=all 로 바꿨다. 다만 acks=all 은 P99 응답시간이 약 2~3배 늘어서, **챗봇 LLM 로그처럼 일부 손실이 허용되는 토픽은 acks=1 로 분리**했다. 안정성과 성능의 균형."

이런 식으로 **"토픽마다 다르게 설정했다"** 가 말할 수 있으면 한 단계 올라가는 답변.

### 7.5 같이 보면 좋은 설정들

| 설정 | 뜻 | 권장값 |
|---|---|---|
| `acks` | 위 표 참고 | 금전 거래는 `all`, 로그성은 `1` |
| `enable.idempotence` | producer 중복 발행 방지 | `True` (강력 권장) |
| `retries` | 실패 시 재시도 횟수 | `5~10` (idempotence 켜야 안전) |
| `max.in.flight.requests.per.connection` | 동시에 응답 안 받고 보낼 수 있는 요청 수 | `5` (idempotence 켰을 때) |
| `min.insync.replicas` | broker 측 설정. acks=all 일 때 최소 몇 개 replica 가 살아있어야 쓰기 허용 | `2` (broker 3대 환경) |

---

## 8. 리밸런싱과 순서 유지의 함정

대량 트래픽에서 진짜 골치 아픈 두 가지.

### 8.1 컨슈머 그룹과 파티션 분배

Consumer Group 안의 컨슈머들은 토픽의 파티션을 나눠서 처리함.

```
Topic: settlement (파티션 3개)
   Partition 0 ──▶ Consumer A
   Partition 1 ──▶ Consumer B
   Partition 2 ──▶ Consumer C
```

Consumer B 가 죽으면? → 카프카가 자동으로 재분배:

```
Topic: settlement
   Partition 0 ──▶ Consumer A
   Partition 1 ──▶ Consumer A  (A 가 2개 맡음)
   Partition 2 ──▶ Consumer C
```

이걸 **리밸런싱(rebalancing)** 이라고 함.

### 8.2 리밸런싱의 함정

리밸런싱이 일어나는 순간:
- B 가 P1 을 처리 중이었는데 → A 가 받음 → **같은 메시지 또 처리 (중복)**
- B 가 처리 끝났는데 commit 전에 죽음 → A 가 같은 거 처리 (중복)
- 리밸런싱 진행 중 ~수 초간 메시지 처리가 멈춤 (지연)

**대응**:
- **멱등 컨슈머**: 위 6장에서 다룬 그거. 중복 받아도 결과 같음
- `session.timeout.ms` 짧게: 죽은 컨슈머 빨리 감지
- `max.poll.interval.ms` 길게: 핸들러가 오래 걸려도 죽었다고 오해 안 받음

### 8.3 순서 유지

카프카는 **같은 파티션 안에서만 순서를 보장**한다.

문제 시나리오:
```
같은 계좌(ACC123)의 이벤트:
  1. 입금 +100만원 → 파티션 0
  2. 출금 -50만원  → 파티션 1
```

이렇게 흩어지면, Consumer A 가 파티션 0 을 빨리 처리, Consumer B 가 파티션 1 을 느리게 처리할 경우:
- A: balance = 100만원
- B: balance = -50만원 (입금 처리 전에 출금 시도) → **잔액 부족 에러**

**해결: 파티션 키 지정**

```python
await send_event(
    "transfer.settlement.requested",
    payload,
    key=f"ACC{account_id}",  # ← 같은 계좌는 같은 파티션으로
)
```

키가 같으면 같은 파티션으로 가서 순서 보장. 다른 계좌끼리는 다른 파티션에서 병렬 처리.

### 8.4 우리 코드 현황

`kafka.py:103` 의 `send_and_wait(topic, value=payload, key=key)` 가 key 를 받게 되어 있긴 한데, 부르는 쪽 (`transfer.py:604`) 에서 거의 안 넘김 → 키 없이 발행 → 라운드로빈으로 흩뿌려짐 → 순서 보장 안 됨.

지금은 파티션이 1개라 결과적으로 순서가 보장되긴 한데, 파티션 늘리는 순간 깨짐.

---

## 9. 모니터링 — 어떤 지표를 봐야 하는가

### 9.1 한 단어 답: **Consumer Lag**

> "토픽에 쌓인 메시지 수 - 컨슈머가 읽은 수"

이게 0에 가까우면 건강. 점점 늘어나면 = 컨슈머가 트래픽 못 따라감 = 곧 터질 신호.

### 9.2 봐야 할 지표 카탈로그

**Broker 측 지표**:

| 지표 | 의미 | 위험 신호 |
|---|---|---|
| `kafka_server_BrokerTopicMetrics_MessagesInPerSec` | 토픽에 초당 들어오는 메시지 수 | 평소 대비 10배 폭증 |
| `kafka_server_BrokerTopicMetrics_BytesInPerSec` | 초당 유입 바이트 | 디스크 IO 한계 근접 |
| `kafka_log_LogSize` | 토픽별 디스크 점유 | 디스크 80% 넘으면 비상 |
| `kafka_controller_KafkaController_ActiveControllerCount` | 컨트롤러 상태 (KRaft) | 0 이면 클러스터 사망 |
| `kafka_server_ReplicaManager_UnderReplicatedPartitions` | 복제 안 된 파티션 수 | 0 이 아니면 즉시 알람 |

**Producer 측 지표** (앱 안에서 메트릭으로 뽑기):

| 지표 | 의미 | 위험 신호 |
|---|---|---|
| `kafka_producer_send_success_total` | 발행 성공 카운트 | 갑자기 0 이 되면 producer 죽음 |
| `kafka_producer_send_failure_total` | 발행 실패 카운트 | 분당 N건 이상 시 알람 |
| `kafka_producer_send_latency_p99` | 발행 P99 응답시간 | 평소 대비 5배 증가 |
| `kafka_send_skipped_no_producer_total` | producer 다운으로 스킵된 수 (우리 코드) | 0 이어야 함 |

**Consumer 측 지표** (가장 중요):

| 지표 | 의미 | 위험 신호 |
|---|---|---|
| **`kafka_consumer_lag`** | 토픽-파티션-그룹별 lag | 1000 이상 지속 시 알람 |
| `kafka_consumer_records_consumed_total` | 처리한 메시지 수 | 0 으로 떨어지면 컨슈머 죽음 |
| `kafka_consumer_records_lag_max` | 최대 lag | 시간당 증가 추세면 처리량 부족 |
| `kafka_handler_failed_total` (우리 코드) | 핸들러 예외 카운트 | 분당 N건 이상 시 알람 |
| `kafka_handler_duration_p99` | 핸들러 P99 처리 시간 | 평소 대비 폭증 → 외부 의존(DB, LLM) 점검 |
| `kafka_rebalance_total` | 리밸런싱 횟수 | 시간당 1회 이상이면 비정상 |

**DLQ 지표**:

| 지표 | 의미 | 위험 신호 |
|---|---|---|
| `kafka_dlq_messages_total` | DLQ 에 들어간 메시지 수 | 0 이 아니면 무조건 알람 |
| `kafka_dlq_oldest_message_age` | DLQ 가장 오래된 메시지 나이 | 1시간 이상이면 처리 필요 |

### 9.3 어떻게 보여줄까

#### 모니터링 도구 비교 (왜 provectus 를 골랐나)

카프카 UI/모니터링 도구는 여러 개다. 우리가 쓴 `provectus/kafka-ui` 는 그중 가볍고 무료라
가장 흔히 쓰는 걸 고른 것.

| 도구 | 성격 | 무료 | 우리한테 |
|---|---|---|---|
| **Provectus Kafka UI** (선택) | 가벼운 웹 UI — 토픽/메시지/lag/컨슈머 | 완전 무료 | 컨테이너 1개·설정 2줄. 데모/포폴 최적 |
| AKHQ | 비슷한 웹 UI, 권한관리 강함 | 무료 | 거의 동급, 설정 조금 더 |
| Redpanda Console | UI 풍부 (구 Kowl) | 무료(일부 유료) | 좋지만 Redpanda 색이 강함 |
| Confluent Control Center | 상용 끝판왕 (모니터링+알람+스키마) | 유료 | 오버스펙 + 돈 |
| Conduktor | 상용 데스크탑/웹 | 부분 유료 | 데모엔 과함 |
| Kafdrop | 아주 가벼운 옛날 UI | 무료 | 기능 적음, 관리 뜸함 |
| **Prometheus + Grafana** | UI 아님 — 메트릭+대시보드+자동알람 | 무료 | 운영 정석. 구축 품 많이 듦 |

핵심 구분: Provectus/AKHQ/Redpanda/Kafdrop 은 **"사람이 클릭해서 지금 상태를 보는 UI"** 라 서로
대체재다. Prometheus+Grafana 는 결이 달라서 **메트릭을 시계열로 쌓고 자동 알람**(lag 1000 넘으면
슬랙)을 거는 용도 — 실무에선 보통 **둘 다** 쓴다(평소 알람=Grafana, 깊이 보기=kafka-ui).

provectus 를 고른 이유: 도입 비용 최소(컨테이너 1개+환경변수 2줄), 토픽·lag·DLQ 가시화 다 됨,
완전 무료, 스크린샷 뽑기 좋음. 운영 단계로 가면 자동 알람 위해 Prometheus+Grafana 추가(실험 9).

**옵션 1: Kafka UI (제일 쉬움 — 실제로 도입함, [`kafka-lab.md`](./kafka-lab.md) 실험 1)**

```yaml
# docker-compose.yml 에 실제로 추가된 형태
kafka-ui:
  image: provectuslabs/kafka-ui:latest
  ports: ["8090:8080"]   # 호스트 8090 → UI (흔한 8080 회피)
  environment:
    KAFKA_CLUSTERS_0_NAME: bank-portfolio
    KAFKA_CLUSTERS_0_BOOTSTRAPSERVERS: kafka:9092
  depends_on:
    kafka: { condition: service_healthy }
```

브라우저에서 **localhost:8090** 접속 → 토픽, 메시지, lag, 컨슈머 그룹 다 보임. **포트폴리오 스크린샷 1장 무조건 확보**.

**옵션 2: Prometheus + Grafana (정석)**

```
Kafka ──▶ JMX exporter ──▶ Prometheus ──▶ Grafana 대시보드
                                  │
                                  └─▶ Alertmanager ──▶ 슬랙/이메일
```

대시보드 패널 예시:
- 토픽별 throughput (메시지/초)
- 컨슈머 그룹별 lag (실시간 라인 그래프)
- DLQ 메시지 수 (게이지)
- 리밸런싱 빈도 (시간별 막대)

### 9.4 알람 룰 예시

```yaml
# Prometheus alerting rules
- alert: KafkaConsumerLagHigh
  expr: kafka_consumer_lag > 1000
  for: 5m
  annotations:
    summary: "컨슈머 {{ $labels.group }} 가 {{ $labels.topic }} 에서 1000개 이상 밀렸음"

- alert: KafkaProducerDown
  expr: rate(kafka_send_skipped_no_producer_total[1m]) > 0
  annotations:
    summary: "Kafka producer 가 다운된 상태로 메시지가 누락되는 중"

- alert: KafkaDLQMessageDetected
  expr: kafka_dlq_messages_total > 0
  annotations:
    summary: "DLQ 에 메시지가 들어왔음 — 수동 확인 필요"
```

### 9.5 면접 답변 패턴

> "Consumer lag 을 최우선 지표로 보고, **시간당 1000건 이상 누적되면 슬랙 알람**을 받게 했다. Producer 측은 send_failure rate 와 P99 latency 를, 핸들러 측은 실패 카운트와 DLQ 적재 수를 본다. Kafka UI 로 토픽별 상태를 시각화하고, 알람은 Grafana Alertmanager 가 처리한다."

---

## 10. 10만 트래픽이 오면 어디부터 터질까

| 어디서 | 무슨 일 | 왜 |
|---|---|---|
| settlement 토픽 | 컨슈머 1대로는 못 따라감 | **파티션 키 없음** → 토픽이 사실상 1파티션 → 컨슈머도 1대만 일함 |
| send_and_wait | API 응답 P99 가 폭증 | `acks=all` + 동기 대기. 카프카 응답 늦으면 사용자 화면도 늦음 |
| chatbot.llm.calls | 토픽 폭발 | 모든 LLM 호출마다 발행 → 챗봇 트래픽 × 호출 횟수. **샘플링 필요** |
| FDS 평가 | 분 단위로 지연 | 컨슈머 1대 → 트래픽 폭주 시 백로그 쌓임 → 사기 거래 늦게 잡힘 |
| correlation_id 맵 | OOM 후보 | timeout 시 unregister 호출 누락 경로 있으면 누수. 명시적 max size 없음 |
| broker | 디스크 1대 SPOF | replication-factor=1, broker 1대. 디스크 깨지면 전체 토픽 손실 |

### 파티션이 뭐냐 (추가 설명)

토픽 안은 사실 여러 줄(파티션)로 나뉘어 있음. 컨슈머는 파티션 단위로 메시지를 가져감.
- 파티션 1개 + 컨슈머 10대 = 9대는 놀고 1대만 일함
- 파티션 10개 + 컨슈머 10대 = 10대가 골고루 일함

**파티션 키**: 어떤 메시지를 어느 파티션에 넣을지 결정하는 값. 예를 들어 `ACCOUNT_ID` 를 키로 쓰면 → 같은 계좌의 이벤트는 항상 같은 파티션 → 순서 보장 + 부하 분산 둘 다 됨.

### 처리량을 높이는 방법 (정리)

| 방법 | 효과 | 주의 |
|---|---|---|
| 파티션 늘리기 | 컨슈머 병렬도 ↑ | 한 번 늘리면 줄이기 어려움. 키 기반 순서 깨질 수 있음 |
| 컨슈머 인스턴스 늘리기 | 처리량 ↑ | 파티션 수만큼만 효과 있음 (그 이상은 놀음) |
| `batch.size` / `linger.ms` 늘리기 (producer) | 배치 발행으로 throughput ↑ | latency 살짝 증가 |
| `fetch.min.bytes` 늘리기 (consumer) | 배치 수신으로 throughput ↑ | latency 살짝 증가 |
| `compression.type=lz4` | 네트워크·디스크 절약 | CPU 약간 사용 |
| 핸들러 안에서 비동기/병렬 처리 | 단일 컨슈머 throughput ↑ | 순서 보장 깨질 수 있음 |

---

## 11. 테스트 시나리오 — 진짜 잘 도는지 검증

"잘 동작해요" 는 말로 끝나면 안 되고, **시나리오 × 측정값** 으로 증명해야 함.

### 11.1 부하 테스트 (정상 상황 한계 찾기)

**툴**: [k6](https://k6.io/) — JS 로 시나리오 짜는 부하 테스트 도구. 가볍고 결과 깔끔.

**시나리오 1: 이체 부하 테스트**

```javascript
// k6/transfer-load.js
import http from 'k6/http';
import { check } from 'k6';

export const options = {
  stages: [
    { duration: '30s', target: 100 },   // 30초 동안 100 VU 까지 점진 증가
    { duration: '2m',  target: 1000 },  // 2분간 1000 VU 유지
    { duration: '30s', target: 0 },     // 종료
  ],
};

export default function () {
  const payload = JSON.stringify({
    from_account: '1111-1111',
    to_account:   '2222-2222',
    amount:       Math.floor(Math.random() * 100000),
  });
  const res = http.post('http://localhost:8000/api/transfer/external', payload, {
    headers: { 'Content-Type': 'application/json' },
  });
  check(res, { 'status 200': r => r.status === 200 });
}
```

**측정해야 하는 것**:

| 지표 | 어떻게 본다 | 목표 |
|---|---|---|
| API P50/P95/P99 응답시간 | k6 결과 | P99 < 500ms |
| Settlement lag | Kafka UI / Grafana | 테스트 종료 후 30초 안에 0으로 회복 |
| send_event 실패율 | 로그 카운트 | 0% |
| 중복 처리율 | DB 에 같은 TRANSFER_ID 가 2번 SETTLED 됐는지 | 0% |
| 누락률 | API 호출 수 vs DB 에 SETTLED 된 수 | 0% (= 일치) |

**예상 결과 시나리오**:
- 100 VU: 무난히 처리됨, lag 0 유지
- 500 VU: lag 100~300 일시적으로 쌓임, 5초 안에 회복
- 1000 VU: lag 1000+ 지속, P99 폭증 → **여기가 한계점**

**개선 후 재측정** → "파티션 4개로 늘리고 컨슈머 4개 띄웠더니 1500 VU 까지 lag 0 유지" 같은 식으로 before/after 비교.

### 11.2 장애 주입 테스트 (Chaos)

**시나리오 2: 카프카 broker kill**

```bash
# 부하 돌리는 중에
docker kill bank-portfolio-kafka

# 30초 후 복구
docker start bank-portfolio-kafka
```

**검증할 것**:
- 다운 동안 발생한 이체가 사라졌는가? → **outbox 패턴 검증**
- 복구 후 밀린 메시지가 모두 처리되는가?
- 중복 처리 0건인가?
- API 응답은 어떻게 되는가? (graceful degrade 동작 확인)

**시나리오 3: 컨슈머 kill (리밸런싱 테스트)**

```bash
# 컨슈머 2대 띄워두고 부하 중에
docker kill bank-backend-2

# 리밸런싱 일어나고, 살아남은 1대가 모든 파티션 받는지 확인
# 그 사이 처리된 메시지 중복/누락 0인지 확인
```

**시나리오 4: 디스크 가득 채우기**

```bash
# Kafka 데이터 디렉토리 99% 까지 채워서 쓰기 실패 유도
docker exec bank-portfolio-kafka fallocate -l 10G /var/lib/kafka/data/dummy
```

**검증**:
- producer 가 에러 처리 잘 하는가?
- 알람이 뜨는가?
- 디스크 비우면 자동 복구되는가?

**시나리오 5: 핸들러가 느려짐**

```python
# settlement 핸들러에 sleep 인위 주입
async def handle_settlement_requested(payload):
    await asyncio.sleep(5)  # 5초 처리 시뮬
    ...
```

**검증**:
- lag 이 어떻게 쌓이는가?
- `max.poll.interval.ms` 넘어서 리밸런싱 일어나는가?
- 알람이 뜨는가?

### 11.3 설정값 검증 — A/B 비교

같은 부하를 주고 설정만 바꿔서 측정:

| 실험 | 설정 | 결과 (예상) |
|---|---|---|
| A | `acks=1`, 파티션 1 | P99 80ms, 1000 VU 한계 |
| B | `acks=all`, 파티션 1 | P99 220ms, 700 VU 한계 |
| C | `acks=all`, 파티션 4, 컨슈머 4 | P99 240ms, 2000 VU 한계 |
| D | C + `batch.size=32KB`, `linger.ms=10` | P99 260ms, 3000 VU 한계 |

→ 표 + 그래프로 README 에 넣으면 **"숫자로 증명되는 시스템"** 의 강한 발표 재료.

### 11.4 테스트 결과 문서화

`docs/kafka-load-test-results.md` 같이 별도 파일에:
- 시나리오별 실행 일시
- 사용한 설정값
- k6 결과 스크린샷
- 결론 (현재 한계, 다음 개선 후보)

이게 진짜 면접에서 강한 답변이 됨.

---

## 12. 설정값 튜닝 가이드

### 12.1 어디서부터 만질까

**기본 원칙**: 한 번에 하나만 바꾸고, 부하 테스트로 효과 측정.

### 12.2 자주 만지는 설정 5개

#### Producer 측

| 설정 | 기본값 | 추천 | 효과 |
|---|---|---|---|
| `acks` | 1 | 금전 = `all`, 로그 = `1` | 안전성 |
| `enable.idempotence` | False | **True** | 중복 발행 방지 |
| `retries` | 0 | `5~10` | 일시 장애 복구 |
| `batch.size` | 16KB | `32KB~64KB` | throughput ↑ |
| `linger.ms` | 0 | `5~20ms` | 배치 모이게 살짝 대기 |
| `compression.type` | none | `lz4` | 네트워크/디스크 절약 |

#### Consumer 측

| 설정 | 기본값 | 추천 | 효과 |
|---|---|---|---|
| `enable.auto.commit` | True | **False** + 수동 commit | 중복/누락 제어 |
| `auto.offset.reset` | latest | `earliest` (운영) | 컨슈머 다운 동안 메시지 못 받는 것 방지 |
| `max.poll.records` | 500 | `100~500` | 한 번 가져올 메시지 수 |
| `max.poll.interval.ms` | 5분 | 핸들러 P99 × 2 | 핸들러 오래 걸려도 리밸런싱 안 일어나게 |
| `session.timeout.ms` | 10초 | `10~30s` | 죽은 컨슈머 감지 속도 |
| `fetch.min.bytes` | 1 | `1KB~10KB` | 배치 수신 |

#### Broker 측 (운영 환경)

| 설정 | 기본값 | 추천 | 효과 |
|---|---|---|---|
| `num.partitions` (토픽 기본) | 1 | `3~10` | 병렬 처리 |
| `default.replication.factor` | 1 | **3** | 디스크 1대 죽어도 살아남음 |
| `min.insync.replicas` | 1 | **2** (RF=3 일 때) | acks=all 의 진짜 안전성 |
| `log.retention.hours` | 168 (7일) | 케이스별 | 디스크 vs 재처리 기간 |

### 12.3 우리 프로젝트에 당장 적용할 변경 (예시)

```python
# kafka.py 의 start_producer
p = AIOKafkaProducer(
    bootstrap_servers=_BOOTSTRAP,
    value_serializer=lambda v: json.dumps(v, ensure_ascii=False).encode("utf-8"),
    key_serializer=lambda k: str(k).encode("utf-8") if k is not None else None,
    acks="all",
    enable_idempotence=True,          # ★ 추가
    max_in_flight_requests_per_connection=5,  # idempotence 와 같이
    compression_type="lz4",           # ★ 추가
    linger_ms=10,                     # ★ 추가
)
```

```python
# kafka.py 의 start_consumer
c = AIOKafkaConsumer(
    topic,
    bootstrap_servers=_BOOTSTRAP,
    group_id=gid,
    value_deserializer=lambda v: json.loads(v.decode("utf-8")),
    auto_offset_reset="earliest",     # ★ latest → earliest
    enable_auto_commit=False,         # ★ False 로
    max_poll_interval_ms=600000,      # ★ 10분 (핸들러 LLM 호출 대비)
)
# ...
async for msg in c:
    try:
        await handler(msg.value)
        await c.commit()              # ★ 핸들러 성공 후 수동 commit
    except Exception:
        # DLQ 로 발행 + commit (skip)
        ...
```

이렇게 바꾼 효과를 **11장 테스트 시나리오로 검증**해야 한다.

---

## 13. 개선 로드맵 (포트폴리오·면접 관점)

### P0 — 이번 주 작업, 임팩트 큼

1. Producer `enable_idempotence=True` 추가 (1줄)
2. Consumer `auto_commit=False` + 수동 commit (10줄)
3. **DLQ 토픽** 도입 (settlement, fds 만이라도)
4. **Kafka UI** 컨테이너 추가 → 화면으로 lag 보기 (스크린샷 확보)
5. `auto.offset.reset=earliest` 로 변경

### P1 — 구조 손대는 거, 발표 임팩트 큼

6. **Outbox 패턴**으로 settlement / fds 발행 전환
7. **파티션 키** = `ACCOUNT_ID` or `TRANSFER_ID`
8. chatbot trace 샘플링 (예: 10%, 에러는 100%)
9. Prometheus + Grafana 대시보드 (lag, throughput, error rate)

### P2 — 검증·실험 (가장 강한 발표 재료)

10. 부하 테스트 (k6) → settlement 10k TPS → lag/loss/duplicate 측정 → 그래프 저장
11. Chaos 시나리오 → broker kill 후 복구 → 손실 0 / 중복 0 증명
12. 컨슈머 kill → 리밸런싱 검증
13. 설정값 A/B 비교 (acks 1 vs all, 파티션 1 vs 4) → 표 + 그래프

### P3 — 운영 성숙도

14. broker 3대 + replication factor 3 (도커 컴포즈 확장)
15. `min.insync.replicas=2` 설정
16. 토픽별 retention 정책 (FDS 30일, 챗봇 trace 7일)

---

## 14. 발표용 한 줄 스토리

> "단순히 카프카를 붙인 게 아니라, **at-least-once + 멱등 컨슈머 + outbox** 셋트로
> effectively-once 를 만들었고, **broker kill / consumer kill / disk full** 3가지
> 카오스 시나리오로 메시지 무손실·무중복을 증명했다. Kafka UI 와 Prometheus 로
> consumer lag 을 실시간 추적하고, 1000건 이상 누적되면 슬랙 알람을 받는다.
> **acks=all + 파티션 4 + 컨슈머 4** 구성에서 부하 테스트 결과 P99 240ms / 2000 VU 까지 lag 0 유지."

이 한 줄을 진짜로 말할 수 있게 만드는 게 다음 작업의 목표.

---

## 15. 더 공부할 거리 (선택)

- **Kafka 공식 docs — Quickstart**: 30분짜리. Producer/Consumer CLI 직접 쳐보면 감 잡힘.
- **"Designing Data-Intensive Applications"** 11장 (Stream Processing): 카프카 같은 시스템이 왜 필요한지 원리부터 설명.
- **Confluent 블로그 — Exactly-once Semantics**: 중복/누락 다루는 정석 글.
- **Burrow** (LinkedIn 오픈소스): 카프카 lag 모니터링 표준 도구. Prometheus 보다 카프카 전용으로 더 정교함.

---

## 부록: 용어 사전

| 용어 | 한 줄 설명 |
|---|---|
| **Offset** | "내가 토픽에서 어디까지 읽었는지" 기록하는 번호 |
| **Consumer Group** | 같은 토픽을 나눠서 처리하는 컨슈머들의 팀. 같은 그룹 안에서는 파티션이 분배됨 |
| **Partition** | 토픽 안의 줄. 줄 수만큼 병렬 처리 가능 |
| **Replication Factor** | 같은 데이터를 broker 몇 대에 복사할지. 1이면 broker 1대 죽으면 끝 |
| **Leader / Follower** | 파티션의 주인공(leader) 과 백업(follower). 쓰기는 leader 에만, follower 는 복제만 |
| **ISR (In-Sync Replica)** | leader 와 동기화된 상태인 replica 들. acks=all 은 ISR 전부의 응답을 기다림 |
| **acks** | producer 가 "잘 받았어요" 확인을 어디까지 기다릴지. `0` / `1` / `all` |
| **idempotent (멱등)** | 같은 작업을 여러 번 해도 결과가 한 번 한 것과 같음 |
| **Rebalancing** | 컨슈머 그룹 멤버가 바뀔 때 파티션을 다시 분배하는 과정 |
| **DLQ (Dead Letter Queue)** | 실패한 메시지 보관소 |
| **Lag** | 토픽에 쌓인 메시지 수 - 컨슈머가 읽은 수. 작을수록 건강함 |
| **KRaft** | Zookeeper 없이 카프카 혼자 컨트롤러 역할 하는 모드 (3.x 이상) |
| **Outbox 패턴** | DB 트랜잭션 안에 메시지를 같이 저장 → 별도 워커가 카프카로 발행. 손실 방지의 정석 |
| **Backpressure (백프레셔)** | 컨슈머가 못 따라갈 때 토픽이 버퍼 역할로 트래픽을 흡수해주는 것 |
| **correlation_id** | request-reply 패턴에서 요청과 응답을 매칭하는 식별자 |
