# 전환 후 비교 (2026-11-27)

비교 대상: 전환 전 `5d4663a`(before.md) ↔ 전환 후 `dev` 브랜치.
같은 격리 DB(로컬 DB 복원본), 같은 시점에 전/후를 번갈아 쟀다. 서버 없이 일회용 컨테이너에서 스크립트만 돌렸고, 다른 무거운 작업은 멈춘 상태다.

## 1. 테스트

| 항목 | 전 | 후 |
|---|---|---|
| pytest (CI 와 같은 새 이미지 `backend/Dockerfile` 빌드 + `requirements-dev.txt`) | 25건 중 16 실패(마스킹 기대값 오래됨) | **131 통과** (PG 읽기 전용·백오피스 SQL 포함, 빈 DB 에서도 131 통과) |
| `pip check` | - | 깨진 의존성 없음 |
| frontend-admin `tsc --noEmit` · `npm run build` | - | 통과 (/observability 첫 로드 112kB, mermaid 는 동적 import) |
| GitHub Actions | 없음 | `.github/workflows/ci.yml` 추가 — **push 를 하지 않아 실제 실행은 확인 못 함** |

테스트 내역(131): 경로 회귀 31(전환 전 코드로 먼저 통과) · 라우터 분기·그래프 28 · 에이전트별 10 · 도구 안전 13(금지 도구·소스·읽기 전용 래퍼·PG) · 어댑터·비용 9 · 실행 기록 4 · 백오피스 API 6 · 새 컬럼 없을 때 4 · 실제 PG 백오피스 1 · 기존 마스킹 25.

## 2. 검색 평가 (eval_rag.py, 102문항)

검색은 같은 SQL 을 `PgVectorFaqRetriever`(BaseRetriever) 로 옮겼고, `eval_rag.py` 도 그 SQL 을 쓰게 했다.

| 지표 | 전 | 후 |
|---|---|---|
| Hit@5 | 81/92 = 0.880 | 81/92 = 0.880 |
| MRR | 0.783 | 0.783 |
| 거절 (거리만 / +off-scope 가드) | 2/6 · 6/6 | 2/6 · 6/6 |
| 가드 (authz/multi/profanity) | 3/4 | 3/4 |

전체 출력(검색 실패 11건 목록, 거절 임계값 sweep 포함)이 전후 **글자 하나 다르지 않다**.

## 3. 경로 비교 — LLM 없는 경로 (키를 비운 상태, 전/후 번갈아 4회씩, cold 1회차 제외)

### 3-1. 응답이 같은가 (`eval_chat_paths compare`, 131요청 × 3회)

- 매 회차 **다른 곳 11건, 나머지 120건은 tier·intent·confidence·출처·버튼·연계 질문·문구가 모두 같음**
- 다른 11건은 모두 B1 수정: 관리자 VECTOR 질문(골든셋 10 + R21)이 전에는 `TypeError`(500), 후에는 `VECTOR / LOW / "관련 약관 [첫 후보 제목] 을 확인하세요."`

### 3-2. 지연 (요청 375건씩, 각 회차 첫 요청 = 임베딩 모델 로드 제외)

| 경로 | 전 p50 / 평균 (ms) | 후 p50 / 평균 (ms) |
|---|---|---|
| 전체 | 83.0 / 88.9 | 83.7 / 95.3 |
| FAQ·KEYWORD (219) | 87.8 / 102.1 | 87.4 / 110.6 |
| 가드·되묻기·상품·사고 (75) | 9.4 / 9.6 | 14.5 / 18.3 |
| 근거 부족 (12) | 113.0 / 156.2 | 81.6 / 91.7 |

- 회차별 전체 p50: 전 98.1 · 78.6 · 79.3 / 후 88.8 · 83.0 · 79.0 → 회차 사이 흔들림(±10ms)이 전후 차이보다 크다.
- 늘어난 몫은 **요청당 약 +5ms(p50, 가드 경로)**. 실행 기록을 끈 상태(`AGENT_TRACE_ENABLED=0`) 1회: 가드 p50 14.1ms → 대부분 LangGraph 실행 비용이고, 기록 저장(같은 연결 SAVEPOINT 안 INSERT 2번)은 p50 기준 1ms 미만.
- 이유: 그래프 노드 3~4개 실행 + 도구 호출이 LangChain `ainvoke`(콜백 관리자)를 거침 + 도구마다 읽기 전용 트랜잭션(BEGIN/COMMIT). LLM 경로(수백~수천 ms)에 비하면 작아 받아들임.

## 4. 경로 비교 — LLM 경로 (Groq `openai/gpt-oss-20b`, 전/후 1회씩, `--pace 60`)

비교 짝: **before_B**(전환 전 코드 + 모델 이름만 교체, `--pace 40`) ↔ **after_1**(전환 후, `--pace 40`).

| 항목 | 전 (before_B) | 후 (after_1) |
|---|---|---|
| 첫 요청 126건의 tier·intent·confidence·출처·버튼·연계 질문 | - | **126건 모두 같음** (LLM 이 쓴 문구만 비교에서 뺌) |
| LLM 이 답한 VECTOR | 23/23 | 17/23 (끝 6건 Groq 분당 한도 429 → 대체 문구) |
| LLM 답 1건당 입력·출력 토큰 | 1,526 / 246 | 1,485 / 249 |
| LLM 답 1건당 비용 | $0.000188 (단가 × 토큰) · 원화는 환율 미확인 | $0.000186 · 원화는 환율 미확인 |
| LLM 호출 평균 지연 | 709ms | 1,058ms — **판단 보류** (아래) |

- 토큰은 같은 프롬프트(시스템 프롬프트·근거 청크 그대로)라 거의 같다. 후의 토큰은 콜백이 응답 `usage_metadata` 를 그대로 적은 값이다.
- 지연은 after_1 이 새 Dockerfile 빌드와 동시에 돌아 조건이 달랐다. 다시 재려고 전/후 짝(`llm_before_2` / `llm_after_2`, `--pace 60`)을 돌렸다.
  하지만 **Groq 무료 플랜 하루 토큰 한도(TPD 200,000)** 를 다 써서 두 측정 모두 LLM 답이 1~2건뿐이었다. 그래서 LLM 지연 비교는 남은 일로 둔다.
  하루 토큰은 답변 평가(답마다 LLM 4번)가 대부분을 썼다. 응답 헤더에는 분당 한도만 보여 측정 중에는 알 수 없었다.
- 캐시 적중(같은 질문 두 번째): 전/후 모두 LLM 을 다시 부르지 않음. after_1 에서 5건 모두 `CACHE_HIT_YN='Y'`, 토큰 0.

## 5. 전환 1회차 측정에서 배운 것 (버린 측정)

- 처음 전환 후 측정(after_1)은 새 Dockerfile 빌드와 동시에 돌려 LLM 없는 경로가 +40ms, VECTOR 가 +740ms 로 나왔다. 조건이 달라 버리고 위처럼 다시 쟀다.
- 그 측정에서도 경로 분포와 문구는 전환 전(before_B)과 같았다(131건 중 다른 곳 0, 캐시 재요청 질문 선택만 달랐음).
- 끝 6건이 Groq 분당 토큰 한도(429)로 대체 문구가 됐다 → `--pace 60` 으로 늘림.

## 6. 바뀐 동작 (의도한 것)

| 항목 | 전 | 후 |
|---|---|---|
| 관리자 VECTOR + LLM 실패 + TERMS 없음 (B1) | 500 | 첫 후보 제목 안내 |
| 기본 모델 | groq llama-3.1-8b-instant(종료) · mistral open-mistral-7b(종료) · HF 이름 오류 | groq openai/gpt-oss-20b · mistral ministral-8b-latest · HF meta-llama/Llama-3.1-8B-Instruct |
| `AI_LLM_CALL_LOG` 토큰 | 전역 `_LAST_USAGE`(동시 요청끼리 섞일 수 있음) | 호출 결과의 usage 그대로 |
| `AI_LLM_CALL_LOG.MODEL_NAME` | `mistral-small`/`router-default` 같은 고정 이름 | 실제 호출한 모델 이름 |
| LLM 로그·캐시 저장 조건 | 제공사 응답에 usage 가 있을 때만 | LLM 답이 있으면 항상(토큰은 없으면 NULL) |
| 응답 필드 | - | `route`, `run_id` 추가 (화면은 쓰지 않음) |
| 라우터 LLM 분류 | 없음 | 있음, 기본 꺼짐(`ROUTER_LLM_FALLBACK=0`) |

## 7. 남은 일

1. **LLM 경로 지연 재측정** — Groq 하루 토큰 한도가 풀린 뒤 `llm_before_2`/`llm_after_2` 짝을 다시 잰다(측정 중엔 답변 평가를 끄거나 `--pace` 를 늘림).
2. ~~환율 `USD_KRW_RATE`~~ — 2026-12-02 해결: 비용은 달러로 저장, 원화는 한국은행 ECOS 매매기준율(기준일 표시). 8장.
3. ~~Mistral·HF 402~~ — 2026-12-02 제공사를 OpenAI·Anthropic 두 개로 바꿈. 8장.
4. **라이브 DB 에 `db/30_agent_trace.sql` 적용** — 적용 전에는 실행 기록만 꺼진다(README "실행 방법"). 라이브의 기본 모델도 같은 문제(종료된 모델)일 가능성이 높다.
5. **이상거래 설명의 고객 실명** — 시드 고객은 가상 페르소나(`05_persona_seed.sql` P-001~005 + 회귀 계정 홍길동)지만, 라이브에는 회원가입이 있어 방문자가 넣은 이름이 외부 LLM 으로 갈 수 있다 → 가명화(예: "고객님") 검토.
6. **`ROUTER_LLM_FALLBACK`** — 기본 꺼짐. 켜기 전에 라우터 대표 질문(R16·R17·R19 같은 부분 신호 사례)으로 LLM 분류 정확도를 재고 켠다.
7. **GitHub Actions 실제 실행** — push 뒤 확인.
8. **로컬 `bank` DB 와 라이브 DB** — 이번 검증은 로컬 DB 복원본(격리 스택)에서만 했다. 메인 스택·라이브는 건드리지 않았다.

## 8. AI 키 정리 · 모델 선택 · 비용 상한 (2026-12-02)

공통 작업 7(`07-model-selection.md`). 키를 OpenAI·Anthropic 두 개로 맞추고, 모델은 관리자가 화면에서 고르게 했다.

| 항목 | 전 | 후 |
|---|---|---|
| 제공사 | Groq → Mistral → HF (`LLM_PROVIDER`, `AGENT_MODEL_*`) | OpenAI · Anthropic 두 키만. Groq·Mistral·HF 호출·패키지 삭제 |
| 모델 순서 | .env (재시작 필요) | 작업 종류(일반 답변·빠른 응답)별 1·2순위를 관리자 화면에서 → `AI_APP_SETTING`, 다음 요청부터 적용 |
| 기본 모델 | Groq `openai/gpt-oss-20b` | Anthropic `claude-haiku-5-5` → OpenAI `gpt-6-luna` (둘 다 입력 $0.10/100만). 처음엔 luna 1순위였으나 배포 당일 OpenAI 무료 등급 하루 토큰 한도("try again in 21h59m", 여러 프로젝트 공유)에 막혀 haiku 1순위로 바꿈 |
| 답변 평가 모델 | balanced | fast (답마다 4번 부르므로) |
| 키 상태 | 로그로만 | 시험 호출로 사용 가능·키 없음·키 틀림·크레딧 없음·모델 없음·요청 한도·시간 초과 (10분 기억) |
| 사용자 모델 선택 | 없음 | 「답변 모델: 자동 ▾」 칩(고객·관리자). 고객은 입력 $0.5/100만 이하만. 고르면 그 모델 하나만, 실패하면 「다른 모델로 다시 물어보기」 |
| 비용 | 원화(환율 미확인 → NULL) | 달러 저장(`COST_USD`), 원화는 ECOS 환율 + 기준일. 오늘·이번 달, 모델·기능·사용자 구분별 |
| 비용 상한 | 없음 | `AI_DAILY_BUDGET_USD` (라이브 $1). 챗봇·백그라운드 전부 묶음. 닿으면 LLM 없이 안내 |
| 모델 설정 저장 권한 | - | `AI_SETTINGS_ADMINS` 사번만 (공개 데모 관리자 계정은 보기만) |
| 임베딩 | 로컬 `jhgan/ko-sroberta-multitask` | 그대로 (OpenAI 로 옮기지 않음 — 저장된 벡터 다시 만들 필요 없음) |

### 확인한 것 (로컬, 실제 키)

- 테스트 160건 통과(실제 PG 포함). 새 테스트: 비용 합계 = 실행 기록 합, 허용 안 된 모델 403, 시험 결과 종류, 응답에 키 없음, 1순위 실패 → 2순위, 상한 도달 안내, 환율 대체 순서, 저장 권한 403, effort 를 지원하는 모델에만 보냄.
- 로컬 DB 복사본(`bank_agentcheck`)에 붙인 확인용 서버에서 실제 키로:
  - 시험 호출: `gpt-6-luna`·`claude-haiku-5-5`·`claude-sonnet-5-5` 사용 가능, `gpt-6.2-sol` 은 **크레딧 없음**(OpenAI 429 "no credits remaining") — 이 키의 계정 상태. 저장 화면이 이 모델을 막았다.
  - 관리자 도우미: 1순위로 저장한 `claude-haiku-5-5` 가 답함, 칩으로 `claude-sonnet-5-5` 를 고르면 그 모델이 답하고 답 아래에 실제 이름 표시. 답변 평가는 `gpt-6-luna`(fast).
  - 고객 API(데모 계정): 칩 목록은 싼 모델 2개(「빠른 답 · gpt-6-luna」, 「꼼꼼한 답 · claude-haiku-5-5」), `claude-sonnet-5-5` 요청은 403, 고른 모델로 답.
  - 비용 카드: 오늘 $0.0074 = 9.82원(ECOS 1,324.7원, 기준일 2026-12-02). 모델별 합 = 전체 = 하루 상한 사용액.
- 고객 화면(3001)은 타입 검사만 했고 브라우저로 열어 보지는 않았다(워크트리에 node_modules 없음). 관리자 화면은 빌드·브라우저 확인.

### 남은 일 (8장)

1. 라이브: `db/31_ai_settings.sql` 적용, 운영 `.env` 에서 `GROQ_API_KEY`·`MISTRAL_API_KEY`·`HUGGINGFACE_API_KEY`·`LLM_PROVIDER` 줄 삭제(백업 뒤), `OPENAI_API_KEY`·`ANTHROPIC_API_KEY`·`ECOS_API_KEY`·`AI_SETTINGS_ADMINS` 추가. 새 이미지(langchain-anthropic) 빌드.
2. `AI_SETTINGS_ADMINS` 에 넣을 비공개 직원 계정을 만든다(공개 데모 계정 ADMIN001 은 넣지 않음).
3. OpenAI 계정 크레딧 — `gpt-6.2-sol` 이 크레딧 없음으로 실패한다. 싼 모델만 쓸 거면 그대로 둬도 된다.

## 9. AI 호출 기록 (2026-12-03)

공통 작업 8(`08-ai-call-logs.md`, 기준 모양 `reports/08-llm-calls-reference-latent.md`). 관리자 「AI 호출 기록」에서 LLM 시도 하나하나를 끝까지 따라간다.

| 항목 | 전 | 후 |
|---|---|---|
| 남는 호출 | 챗봇 VECTOR 성공 호출만 `AI_LLM_CALL_LOG` | 모든 AI 작업의 시도마다 1줄 — 실패·빈 답·2순위 대체·캐시 적중·모델 시험 호출 포함, 실행 id 로 묶음 |
| 원문 | 챗봇 프롬프트·질문·응답 원문을 가리지 않고 기한 없이 | 데모·관리자·자동 작업만 가린 원문 30일, 회원 내용은 숫자·구조만(글자 수·JSON 키). 30일 지나면 원문 칸만 비움 |
| 시스템 프롬프트 | 호출마다 전문 | 해시 버전으로 `AI_PROMPT_TEXT` 에 한 번 |
| 오류 | STEP 의 원문 500자 | 오류 종류(`no_credit`·`rate_limited`·`quota`·`timeout`·`no_model`·`bad_key`·`empty`·`error`) + 키를 가린 원문 |
| 설정·캐시 토큰·비용 | 없음 | 실제로 보낸 max_tokens·effort·temperature(미전송)·제한 시간, 캐시 읽기/쓰기 토큰, 달러 비용 |
| 실행 요약(`AI_AGENT_RUN/STEP`) | 가린 200자 요약 | 회원 내용이면 구조만("[글 23자]") |
| Phoenix | 프롬프트·출력 원문 | span 구조·시간·토큰만(`OPENINFERENCE_HIDE_INPUTS/OUTPUTS=true`) |
| 원문 열람 | 관리자·감사 모두 | ADMIN 만. 감사(AUDIT)는 숫자·구조만 |
| 이상거래 설명 | 고객 실명을 LLM 에 보냄 | 보내지 않음 |

원칙 밖이라 추천안으로 정한 것: Phoenix 원문 숨김, 원문 열람 ADMIN 만, 이상거래 설명 프롬프트에서 실명 빼기, 개인정보처리방침 위탁 표에 AI 제공사(국외) 추가.

### 확인한 것 (로컬 격리 스택, 실제 키)

- 테스트 185건 통과(새 20건 + 실제 PG 조회 SQL 테스트). 관리자 화면 타입 검사·빌드 통과.
- 데모 채팅 1건(VECTOR, `claude-haiku-5-5`): 가린 원문·출처 3개·도구 단계(rewrite_query·search_knowledge·get_follow_ups)·실행 id. 이어진 답변 평가 4건.
- 회원 채팅(새 LLM 호출·캐시 적중)과 그 답변 평가: 원문 칸 모두 NULL, 글자 수·JSON 키만. 실행 요약도 구조만.
- 이상거래 설명 1건(데모 고객): 1순위 `gpt-6-luna` 「한도 소진」(OpenAI 무료 등급 하루 한도) → 2순위 haiku 가 답한 줄 두 개.
- 모델 시험 호출 1줄(토큰 18/4, $0.0000038). 감사 권한으로 열면 원문 대신 "ADMIN 만" 안내.
- 예전 행 소급 정리: 주인 미정 행 0, 원문이 남은 회원 행 0.
- 화면을 열어 보고 찾은 문제 2개를 고쳤다: 실행 id 필터에서 PG 인자 오류(19번 교훈), 먼저 보낸 목록 요청이 늦게 와 거른 결과를 덮던 것.

### 남은 일 (9장)

1. 라이브: `db/32_ai_call_log.sql` 적용 → 배포 → DB 백업 뒤 `purge_ai_call_text --backfill --dry-run` 건수 확인 → 사용자 OK 뒤 `--backfill`(지울 수 없음).
2. 운영 `.env` 에 `OPENINFERENCE_HIDE_INPUTS/OUTPUTS` 가 없어도 compose 기본값이 true 라 그대로 숨김. 라이브 Phoenix 에 이미 쌓인 원문 span 은 이 작업으로 지워지지 않는다(Phoenix 볼륨 정리는 따로 정할 일).
3. Kafka `chatbot.rag.evaluations` 이벤트에는 질문·답이 실려 토픽 보관 기간(기본 7일) 동안 남는다 — 이 작업 범위 밖.
4. 고객 채팅 기록 `AI_CHATBOT_MESSAGE` 는 고객이 자기 대화를 보는 데이터라 원문을 그대로 둔다(처리방침 "챗봇·상담 1년").

