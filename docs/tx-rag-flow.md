# Tx · RAG 흐름 정리 (손그림용)

코드 기준으로 Tx(이체/정산)와 RAG(챗봇) 두 흐름을 그림 + 용어로 정리.
그림 원본은 `docs/img/*.png`, 재생성은 `python docs/_gen_diagrams.py`.

페이지 구조상 화면(`frontend/`, `frontend-admin/`)은 그리기만 하고 실제 처리는
전부 `backend/app/api/* → backend/app/service/*` 에서 일어난다. Tx·RAG 둘 다 service 흐름이다.

---

## 1. Tx — 이체 / 정산

핵심 파일: `backend/app/service/transfer.py`, `backend/app/service/account_verify.py`,
`backend/app/service/kafka.py`, `backend/app/api/transfer.py`

### 1-0. 이체 화면 검증 (실행 전)

![Tx 이체 화면 검증](img/tx-precheck.png)

실제 이체를 쏘기 전에 **이체 화면에서 먼저 검증**한다.

1. **이체 화면 진입** `GET /api/transfer/init` (TR-001) → 출금계좌 **잔액 + 이체한도**(1일/1회)를
   조회해 화면에 표시. (`balance`, `daily_transfer_limit`, `daily_withdraw_limit`)
2. **입금계좌·예금주 검증** `POST /api/transfer/verify-account` → 받는 은행으로 갈림:
   - **당행(098)** = DB 즉시 조회 (`_verify_intra_bank`)
   - **타행** = Kafka **request-reply**. `verify.requested` 발행 → `correlation_id` 로 매칭한
     Future 를 3초 await, 외부은행 시뮬 컨슈머가 `verify.replies` 로 회신. 타임아웃·브로커
     다운이면 진행 허용(후속 reverse).
   - 계좌가 없으면 거부(422), 예금주 불일치는 경고.
3. **화면 체크** — 금액 ≤ 잔액? ≤ 한도? → 통과하면 PIN/비밀번호 입력 후 실행.

실행(`POST /api/transfer`, TR-002) 단계에서 서버가 **다시** 검증한다:
멱등키 → PIN/비밀번호(`_verify_pin_or_password`) → 출금계좌 본인 → 입금계좌 재검증 →
잔액(`FOR UPDATE` 행 잠금 + 부족 시 거부). 화면 체크는 UX, 실제 차단은 서버.

> 한도는 `/init` 이 화면에 내려주는 값으로 화면에서 체크하고, **잔액은 서버가 트랜잭션
> 안에서 `FOR UPDATE` 로 최종 차단**한다. 계좌검증은 당행=DB / 타행=Kafka 왕복으로 갈린다.

### 1-1. 이체 실행 · 정산

![Tx 흐름](img/tx-flow.png)

이체는 받는 은행에 따라 두 갈래로 갈린다.

- **같은 은행(INTRA_BANK)** — DB 트랜잭션 하나로 잔액을 옮기고 즉시 `SETTLED`. Kafka 안 탐.
- **타행(KFTC_SMALL / BOK_LARGE)** — 내 돈을 즉시 차감하고 `PENDING` 으로 기록한 뒤,
  커밋 후에 Kafka 로 정산 요청을 발행한다. 사용자에겐 PENDING 으로 바로 응답하고
  실제 정산은 컨슈머가 나중에 마무리한다.

타행을 비동기로 뺀 이유는 외부 결제망 정산이 시간이 걸리기 때문. DB 커밋을 먼저 하고
그 다음에 이벤트를 쏘는 순서(트랜잭션 경계)가 중요하다 — DB에 안 박힌 이체를
컨슈머가 먼저 처리하는 순서 꼬임을 막는다.

### 한 줄 요약

> Producer가 커밋 후 `key=transfer_id` 로 메시지를 쏘면 → 해시로 파티션 배정 →
> 토픽 파티션들에 쌓임 → Consumer Group 멤버들이 파티션을 나눠 맡아 병렬 처리 →
> 성공 시 파티션별 offset commit(at-least-once) → 실패 시 재시도, 그래도 안 되면 DLQ.
> 같은 이체는 같은 파티션이라 순서 보장, 중복 와도 멱등 가드라 돈 두 번 안 빠짐.

### 용어

| 용어 | 뜻 | 코드 |
|------|-----|------|
| Producer | 이벤트를 카프카에 쏘는 쪽 | `send_event` (kafka.py) |
| Topic | 메시지가 쌓이는 채널 이름 | `transfer.settlement.requested` |
| Consumer | 토픽에서 꺼내 처리하는 쪽 (백그라운드) | `handle_settlement_requested` |
| offset commit (수동) | "여기까지 처리" 도장, 성공 후에만 → at-least-once (유실 0) | `enable_auto_commit=False` |
| 멱등 (idempotent) | 중복으로 와도 결과 안 변함 | producer 멱등 + 핸들러 종결 가드 |
| 재시도 + backoff | 실패 시 1·2·4초 쉬고 최대 3회 | `_handle_with_retry` |
| DLQ | 3회 실패·깨진 메시지(poison pill)를 격리하는 `.dlq` 토픽 | `_to_dlq` |
| acks=all | 복제본까지 기록돼야 성공 처리 (유실 방지) | producer 설정 |
| init (한도·잔액) | 이체화면 진입 시 잔액·이체한도(1일/1회) 조회해 표시 | `GET /init` (TR-001) |
| 계좌검증 | 입금계좌·예금주 확인. 당행=DB / 타행=Kafka 왕복 | `verify_account` |
| request-reply | 타행 검증: 요청 발행 후 `correlation_id` 로 회신 매칭(3s) | `register_reply`/`resolve_reply` |
| 잔액 차단 | 실행 시 `FOR UPDATE` 행 잠금 + 부족 시 거부 (최종 차단=서버) | `_process_intra/inter_bank` |

### 멱등성 3겹 방어 (인과관계 있음)

1. **producer** `enable_idempotence=True` — 네트워크 재시도 시 브로커가 중복 발행 차단
2. **consumer** 수동 offset commit → at-least-once (유실 0, 대신 재전달 가능)
3. **핸들러** `_settlement_is_terminal` 종결 가드 — at-least-once로 재전달이 생겼으니,
   이미 SETTLED된 건을 두 번째에 또 굴려 REVERSE되는 버그를 막는다.

→ 1·2를 켜서 안전해진 대가로 3이 필요해진 구조. (docs/kafka-lab.md 실험 2)

### 토픽 내부 = 파티션

![Tx 파티션](img/tx-partition.png)

| 용어 | 뜻 | 코드 |
|------|-----|------|
| Partition | 토픽을 여러 줄로 쪼갠 것. 병렬 처리의 단위 | 토픽 설정 |
| offset | 파티션 안의 줄 번호. 도장도 파티션별로 찍음 | `TopicPartition(topic, partition): offset+1` |
| key → 파티션 라우팅 | key를 해시해 파티션 결정. 같은 key = 같은 파티션 = 순서 보장 | `send_event(..., key=str(transfer_id))` |
| Consumer Group | 같은 group_id 무리. 카프카가 파티션을 겹치지 않게 분배 | `gid = f"{prefix}.{group}"` |
| concurrency | 같은 그룹에 컨슈머 N개 → 파티션 N개면 처리량 ~N배 | `start_consumer(..., concurrency=N)` |
| Rebalance | 컨슈머가 죽거나 들어오면 파티션 재분배 | 자동 |

- 순서 보장은 파티션 **안에서만**. 파티션이 다르면 전체 순서는 보장 안 됨.
- 컨슈머가 파티션보다 많으면 남는 컨슈머는 논다 (파티션이 병렬도의 천장).

### 1-3. 타행 정산 (이벤트 기반) + 미결 대사

![Tx 정산·대사](img/tx-settlement-recon.png)

핵심 파일: `backend/app/service/external_settlement.py`, `backend/app/service/settlement_recon_worker.py`

타행 정산은 **이벤트 기반(event-driven)**으로 처리한다. 정산 핸들러는 외부은행에 요청을
**던지고 끝**(논블로킹) — 응답을 블로킹으로 기다리지 않는다. 외부은행이 처리 후
`transfer.settlement.completed` 를 발행하면 **완료 컨슈머**(`handle_settlement_completed`)가
한 곳에서 종결한다.

- 완료 이벤트 `outcome=SETTLED` → `SETTLED`
- 완료 이벤트 `outcome=REVERSED` → `REVERSED` (보상 = 출금 복원)
- **완료 이벤트가 안 옴 (유실/요청 유실)** → 이체 `PENDING` 유지. **출금을 복원하지 않는다.**

#### 왜 동기 재호출이 아니라 이벤트 기반인가

> 카프카를 안 쓰면(동기 RPC) 결과를 알 방법은 **응답 올 때까지 그 호출을 재시도**하는 것뿐이다
> (멱등 걸고). 하지만 카프카에선 "응답 올 때까지 재호출"이라는 발상이 셋으로 쪼개진다:
> - **미처리 재시도** = 컨슈머 **at-least-once 재전달**(수동 offset commit)이 자동으로 함
> - **결과 회수** = **완료 이벤트** 구독(논블로킹). 동기 request-reply(Future+timeout)는 컨슈머를
>   블로킹하고 Future가 메모리에만 있어 재시작에 취약 → 그래서 이벤트로 뺐다.
> - **그래도 유실된 잔여 건** = **대사(reconciliation)** 가 주기적으로 재조회
>
> (이전 버전은 request-reply로 구현했었고, 위 이유로 이벤트 기반으로 바꿨다.)

#### 미결 대사 (reconciliation)

완료 이벤트가 안 오면 이체가 `PENDING`에 머문다. **정산 대사 워커**(`settlement_recon_worker`,
5초마다)가 `_RECON_AFTER_SEC`(8s) 넘게 안 끝난 건을 찾아:

- `IN_DOUBT`로 표시하고 외부은행에 `QUERY`(`publish_settlement_query`)를 **다시 던진다** →
  외부은행이 진실을 알면 완료 이벤트 **재발행** → 완료 컨슈머가 종결 (대사도 같은 완료 경로로 합류)
- `_MAX_INDOUBT_SEC`(30s) 넘게도 확정 안 되면 → `MANUAL_REVIEW` + 운영자 알림(수동 처리)

무응답이 가장 위험하다. 상대가 **이미 입금받았는데 완료 이벤트만 유실**됐을 수 있어서, 무응답을
"실패"로 단정해 환불하면 **이중지급**(상대도 받고 우리도 복원)이 된다. 그래서 절대 자동 환불하지
않고, 진실을 추측 없이 **재조회로만 확정**한다.

> 외부은행은 완료 이벤트가 유실돼도 **자기 원장에 진짜 결과를 남긴다**(`_LEDGER`). 그래서 대사가
> 진실을 회수할 수 있다. 검증(라이브 + 결정적): 완료→SETTLED 시 추가 입금 없음(이중지급 0),
> 완료→REVERSED 시 출금 1회만 복원(2차에도 중복 복원 없음), 미결→대사 PROCESSED→SETTLED 회수,
> 장기 미확정→MANUAL_REVIEW(출금 미변경), 라이브 Kafka e2e 종결 확인.

이건 단일 ACID 트랜잭션(2PC)이 아니라 **Saga + 보상 + 대사** 구조다. 두 은행을 한 트랜잭션으로
묶을 수 없으니, 출금/정산을 별도 로컬 트랜잭션으로 쪼개고 실패는 보상으로, 미결은 대사로 메운다.

| 용어 | 뜻 | 코드 |
|------|-----|------|
| 완료 이벤트 | 정산 요청은 논블로킹 발행, 결과는 완료 이벤트로 수신·종결 | `settlement.completed` → `handle_settlement_completed` |
| at-least-once 재전달 | "처리될 때까지 재시도"는 브로커가 (수동 offset commit) | `kafka.py` |
| IN_DOUBT (미결) | 완료 이벤트 안 옴 — 실패 아님. 출금 복원 안 함 (이중지급 방지) | `_mark_in_doubt` |
| reconciliation (대사) | 미결 건을 외부은행에 재조회해 완료 이벤트 재발행 유도 | `settlement_recon_worker` |
| QUERY 재조회 | 외부은행 원장의 진실을 다시 묻기 | `publish_settlement_query` |
| MANUAL_REVIEW | 대사로도 오래 미확정 → 운영자 수동 처리 + 알림 | `_mark_manual_review` |
| 외부은행 원장 `_LEDGER` | 완료 이벤트 유실돼도 진짜 결과 보관 → 대사로 회수 | `external_settlement._LEDGER` |

---

## 2. RAG — 챗봇 검색·생성

![RAG 흐름](img/rag-flow.png)

핵심 파일: `backend/app/service/chatbot.py`

사전 준비(오프라인)로 약관·FAQ·상품·SOP를 청킹→임베딩해 `AI_FAQ`(pgvector)에 넣어둔다.
질문이 오면 정규화→임베딩→코사인 top-k 검색(Retriever)→거리 임계값으로 tier 분기.
가까우면 본문 그대로, 어중간하면 LLM이 검색된 약관을 근거로 합성, 멀면(>0.70) 거절한다.

**청킹·임베딩 방식 (그림 오프라인 띠):**
- **청킹 = 규칙 기반 (모델 아님).** 약관은 마크다운 `## 조항` 단위로 절(clause)별,
  FAQ는 카테고리/질문 정규식으로 Q&A 단위, 직원 SOP는 도메인 키워드 정규식 필터
  (`_parse_terms`/`_parse_faq` in chatbot.py, `data/admin-sop/build_chunks.py`).
- **임베딩 = `jhgan/ko-sroberta-multitask`** (sentence-transformers, 범용 한국어, 768d).
  인덱싱(`build_embeddings.py`)과 쿼리(`_embed_query`)에 **같은 모델**을 써야 같은 벡터공간에서
  코사인 비교가 성립한다. 범용 모델이라 은행 전문용어(디에스알↔DSR)에 약하고, 그게 어휘갭의 원인.

**권한(audience)은 두 단계로 나뉜다 — 함수 안에서 새로 체크하는 게 아니다.**

1. **신원 확정 = 질문 받기 전, 인증에서.** 어느 엔드포인트로 들어오느냐로 결정된다.
   고객 `/api/chatbot`(`current_customer`)은 `audience="USER"`, 직원 `/api/admin/chatbot`
   (`require_admin`)은 `audience="ADMIN"`. 이 값이 질문과 함께 `chat_send` 로 들어온다.
2. **검색 범위 적용 = 검색하는 시점.** 이미 들고 있는 audience 로 SQL `WHERE AUDIENCE_CD`
   범위를 좁힌다. USER는 `USER·BOTH`, ADMIN은 `+ADMIN(SOP)`. 응답을 가리는 게 아니라
   검색 단계에서 처음부터 막아 직원 SOP가 고객에게 안 섞이게 한다 (답변 직전 체크 아님).

거리(distance)가 신뢰도다. 너무 멀면 LLM에게 억지로 합성시키지 않고 솔직히
"못 찾음"으로 거절하는 게 환각 방어의 핵심.

### 한 줄 요약

> 약관을 청킹→임베딩해 pgvector에 미리 넣어둔다. 신원(USER/ADMIN)은 **인증 단계에서 먼저
> 확정**돼 audience로 들어온다. 질문이 오면 정규화→임베딩→**검색 시점에 그 권한으로 범위 적용**→
> 코사인 top-k 검색(Retriever) → 거리 임계값으로 tier 분기 → 가까우면 본문,
> 어중간하면 근거를 넣고 LLM 생성(Generation), 멀면 거절 → Faithfulness로 평가.
> 성능은 골든셋으로 측정하고,
> 하이브리드·리랭커·LLM재작성은 실험 후 기각, 진짜 병목은 어휘갭(vocabulary mismatch)이라
> 쿼리 확장으로 간다.

### 거리 → tier

| 거리 | tier | 행동 | confidence |
|------|------|------|-----------|
| ≤ 0.30 | KEYWORD | FAQ 본문 그대로 | HIGH |
| 0.30~0.50 | FAQ | FAQ 본문 그대로 | MEDIUM |
| 0.50~0.70 (또는 ADMIN) | VECTOR | LLM이 약관 보고 합성 | MEDIUM/LOW |
| > 0.70 | — | 정직한 거절 | LOW |

### 용어 — 채택

| 용어 | 뜻 | 코드 |
|------|-----|------|
| 청킹 (Chunking) | 긴 약관을 조각으로 쪼개기. **규칙 기반**(조항/Q&A/키워드), 모델 아님 | `_parse_terms`·`_parse_faq`·`build_chunks.py` |
| 임베딩 (embedding) | 문장을 vector(768)로. 의미 비슷하면 벡터도 가까움. **인덱싱·쿼리 동일 모델** | `jhgan/ko-sroberta-multitask` (범용 한국어) |
| 정규화 (normalize) | 벡터 길이 1로. 거리 범위가 일정해져 임계값이 의미 가짐 | `normalize_embeddings=True` |
| pgvector / 코사인 `<=>` | DB가 벡터끼리 가까운 정도 계산 | retrieve SQL |
| Retriever | 질문 벡터와 가까운 약관 top-k(5) 가져오기 | retrieve span |
| top-k | 가장 가까운 k개만 LLM에 넘김 (=5) | `LIMIT 5` |
| Generation | 검색된 약관을 근거로 넣고 LLM이 답 작성 | `_llm_chat_completion` |
| RBAC audience | 신원은 인증(엔드포인트)에서 확정 → 검색 시점에 그 권한으로 범위 적용 | `current_customer`/`require_admin` → SQL `AUDIENCE_CD` |
| 거절 (>0.70) | 너무 멀면 LLM 안 부르고 모른다 = 환각 방어 | distance 가드 |
| 골든셋 | 정답지. 성능을 숫자로 측정하는 기준 (baseline 0.880) | `data/rag-golden.jsonl` |
| Faithfulness | LLM 답이 검색 근거 안에 있는가 자동 평가 | `_evaluate_and_publish` |

### 용어 — 실험 후 기각

| 용어 | 뭐였나 | 왜 기각 |
|------|--------|--------|
| LLM 쿼리 재작성 | 질문을 LLM이 다시 써서 검색 | 잘 맞던 질의를 흔들어 net 손해 → 규칙 정규화만 채택 |
| 하이브리드 검색 | 벡터 + BM25(키워드 빈도) 점수 합산 | 측정 결과 회복 0 |
| 리랭커 (Reranker) | top-k를 정밀 모델로 재정렬 | 효과 없음 |
| 불용어/조사/IDF 변형 | 흔한 단어 제거, 희소성 가중 | 전부 회복 0 |

→ 4개 다 기각한 결론: 병목은 토큰 처리가 아니라 구어↔약관 **어휘갭**.
사람은 "디에스알", 약관은 "DSR". 그래서 다음 실험이 쿼리 확장(query expansion).
(docs/rag-lab.md)

### 곁다리 용어

| 용어 | 뜻 |
|------|-----|
| BM25 | 단어 빈도 기반 옛날 검색(의미 X). 하이브리드의 한 축 |
| IDF | 흔한 단어는 덜, 희귀 단어는 더 중요하게 보는 가중치 |
| vocabulary mismatch | 질문 어휘 ≠ 문서 어휘 → 검색 실패. RAG의 진짜 병목 |
| query expansion | 질문에 동의어를 덧붙여 어휘갭 메우기 (다음 실험) |

---

## 3. 두 흐름 비교

| | Tx | RAG |
|---|----|----|
| 모양 | 위→아래 세로 폭포 | 왼→오른 가로 컨베이어 |
| 갈림길 | 같은 은행 / 타행 | 거리 가까움 / 멂 |
| 불확실한 외부 | 정산망 → Kafka 비동기 | 모델 답변 → 근거 검색 |
| 틀릴 가능성 방어 | 멱등·재시도·REVERSED 복원 | 거리 임계값·정직한 거절 |
| 죽어도 살아남기 | Kafka down → in-process fallback | 검색 실패 → 거절 응답 |
| 흔적 남기기 | 구조화 로그·DLQ | AI_LLM_CALL_LOG·Phoenix trace |

공통 원칙: 외부/모델은 못 믿는다 → 경계를 긋고, 실패를 가정하고, 흔적을 남긴다.

### 손그림 메모

- Tx는 세로(Producer↓Topic↓Consumer↓핸들러, 옆구리에 DLQ 가지), RAG는 가로
  (질문→벡터→검색 직진, 끝에서 거리로 4갈래 부채살)로 그리면 안 헷갈림.
- 박스 안엔 영어 한 단어(Producer/Consumer/DLQ/Retriever/embedding), 밖엔 한국어 설명.
- 기각한 것(하이브리드/리랭커)은 점선 박스로 옆에 빼두면 "실험해서 골라낸 설계"가 보인다.
