# 전환 전 기준선 (2026-11-27)

대상 커밋: `5d4663a` (main `b56ae59` 과 백엔드 코드 동일, 차이는 docs 1개)

## 1. 실행 조건

- **격리 스택**: compose 프로젝트 `daon-agent`. 로컬 메인 스택(`bank-portfolio-*`)이 돌고 있고 `container_name` 이 고정이라 같이 띄울 수 없어서 따로 만들었다.
  - pg: 별도 `pgvector/pgvector:pg16`(127.0.0.1:5435). 로컬 `bank` DB 를 `pg_dump -Fc` 로 떠서 `pg_restore`(AI_FAQ 8,566행, 임베딩 포함)
  - kafka·phoenix: 별도 컨테이너(phoenix 127.0.0.1:6007). 같은 Kafka 에 붙으면 테스트 백엔드가 메인의 FDS·정산 메시지를 가로채기 때문
  - 백엔드: before_A·before_B = 기존 이미지 `bank-portfolio-backend:latest` + `git archive 5d4663a` 코드 마운트(8002·8004)
  - 자동이체·대사 워커가 같은 DB 에서 두 번 돌지 않게 **백엔드는 한 번에 하나만** 띄움
  - LLM 키: 로컬 `.env`(값은 출력하지 않음), HF 임베딩 모델 캐시는 메인 컨테이너에서 복사
- **CI**: 없음(`.github` 없음) → 이번 전환에서 추가(after.md).
- Windows Git Bash: `docker exec … /tmp/…` 경로가 바뀌므로 `MSYS_NO_PATHCONV=1`.

## 2. LLM 제공사 상태 (실제 1회 호출)

| 제공사 | 코드의 모델 | 결과 |
|---|---|---|
| Groq | `llama-3.1-8b-instant` | **404 model_not_found** — 2026-08-16 종료 ([Groq deprecations](https://console.groq.com/docs/deprecations)) |
| Mistral | `open-mistral-7b` | **402 billing_no_api_budget_configured** (계정 결제 미설정). 모델도 2025-03-30 종료 |
| HuggingFace | `meta-llama/Meta-Llama-3.1-8B-Instruct` | **400 model does not exist** (이름이 `meta-llama/Llama-3.1-8B-Instruct` 로 바뀜). 바꾼 이름으로는 402(크레딧) |

→ 전환 전 코드는 **LLM 이 하나도 응답하지 않는 상태**였다. 라이브도 같은 키를 쓰면 같을 수 있다(라이브는 확인하지 않음).
그래서 기준선을 둘로 쟀다.
- **before_A**: 전환 전 코드 그대로
- **before_B**: 전환 전 코드에서 모델 이름만 바꿈. groq `openai/gpt-oss-20b`(+`reasoning_effort=low`), HF `meta-llama/Llama-3.1-8B-Instruct`. LLM 경로 비교용

Groq `openai/gpt-oss-20b` 무료 한도: 분당 8,000토큰, 하루 1,000요청(응답 헤더). 측정은 `--pace 40`(LLM 경로 뒤 40초 쉼).

## 3. 기존 테스트

| 테스트 | 결과 |
|---|---|
| `tests/test_logging_masking.py` (unittest 25건) | **9 통과 / 16 실패** — 마스킹 규칙을 바꾼 커밋 13b758f 가 테스트 기대값을 고치지 않음. 전환 1번째 커밋에서 기대값을 새 규칙에 맞춤 → 25/25 |
| 새 회귀 테스트 `tests/test_chat_send_paths.py` (전환 전 코드로 먼저 실행) | 31 중 **30 통과 / 1 실패** — 실패 1건은 B1(아래)을 "고칠 동작"으로 적어 둔 것 |

## 4. 검색 평가 — `python -m app.scripts.eval_rag` (102문항)

| 지표 | 값 |
|---|---|
| Hit@5 (검색 92문항) | **81/92 = 0.880** |
| MRR | **0.783** |
| 난이도별 Hit@5 | easy 7/7 · medium 51/59 · hard 23/26 |
| 거절 (거리만 > 0.70) | 2/6 |
| 거절 (+off-scope 가드) | **6/6** |
| off-scope 정상 오발동 | 0/92 |
| 가드 (authz/multi/profanity) | **3/4** |

## 5. 경로 평가 — `python -m app.scripts.eval_chat_paths run` (골든셋 102 + 라우터 사례 24 = 126문항, 캐시 재요청 포함)

| 항목 | before_A (그대로) | before_B (모델 이름만 교체) |
|---|---|---|
| 요청 수 | 131 | 131 |
| 오류(예외) | **11** (ADMIN VECTOR 10건 TypeError = B1, + 1) | **0** |
| VECTOR 답 중 LLM 답 | 0 (전부 "관련 약관 [제목] 을 확인하세요.") | 23/23 |
| 평균 / p50 / p90 지연(ms) | 341 / 82 / 901 | 346 / 80 / 847 |
| AI_LLM_CALL_LOG 행(LLM) | 0 | 23 |
| LLM 입력·출력 토큰 합 | 0 / 0 | 35,097 / 5,652 (VECTOR 1건당 평균 약 1,526 / 246) |
| LLM 평균 지연(ms) | - | 709 |

경로 분포 (before_B, 첫 요청 126건): FAQ/MEDIUM 44 · KEYWORD/HIGH 30 · VECTOR/LOW 14 · REFUSAL 10 · VECTOR/MEDIUM 9 · 인사·단답 6 · 근거 부족(LOW) 4 · DISAMBIGUATE 4 · SAFETY 3 · RECOMMEND 2

결과 파일(스크래치, 커밋 안 함): `paths_before_A.jsonl`, `paths_before_B.jsonl` + `.summary.json`

## 6. 찾은 기존 결함

- **B1**: ADMIN 은 TERMS 가 없어도 VECTOR 로 가는데, LLM 이 실패하면 `chatbot.py:901` `top_terms['QUESTION']` → TypeError → 500. before_A 에서 ADMIN VECTOR 12문항 중 10건.
- **B2**: 토큰을 전역 `_LAST_USAGE` 에 담아, 동시 요청·답변 평가 task 사이에 값이 섞일 수 있음.
- **B3**: 로그 모델 이름이 실제와 다름(Mistral 은 `open-mistral-7b` 를 부르는데 `mistral-small`, HF 는 `router-default`).
- **B4**: 기본 모델 3개 모두 응답 불가(위 2장).
