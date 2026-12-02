# 에이전트 전환 교훈 — 다온뱅크 (2차)

Interface Hub 파일럿 다음으로 다온뱅크 챗봇을 "기능별 에이전트 + 실행 플로우"(LangGraph + LangChain)로 바꾸며 겪은 것.

## 1. 잘 된 방법

1. **early return 경로마다 회귀 테스트를 먼저 만들고 전환 전 코드로 통과시킨 뒤 옮겼다.**
   `chat_send` 한 함수에 끝나는 경로가 14개(가드 7, 근거 부족 거절, KEYWORD/FAQ/VECTOR·캐시·LLM 실패·찾지 못함) 있었다.
   테스트 픽스처는 패치 지점을 바뀌지 않는 곳에 두었다. `app.db.pool` 전역, `chatbot._EMBED_MODEL`, LLM 은 conftest 한 곳에서 "어댑터가 있으면 `build_chat_model`, 없으면 httpx `_call`"로 갈아 끼웠다.
   그래서 같은 테스트 파일이 전환 전·후 코드에서 그대로 돌았다.
2. **실제 `chat_send` 를 부르는 경로 측정 스크립트(`eval_chat_paths.py`)를 따로 만들었다.**
   기존 `eval_rag.py` 는 검색 품질만 재서, 라우터·가드가 바뀌어도 잡지 못한다.
   골든셋 102문항 + 라우터 대표 질문 24개를 보내 tier·intent·confidence·출처·버튼·문구를 저장하고 `compare` 로 비교한다. LLM 이 쓴 문구만 비교에서 뺀다.
3. **"애매함"을 "근거 부족으로 끝난 질문"으로 좁혔다.**
   다온뱅크 라우터 규칙은 키워드 점수가 아니라 가드 정규식이라, 파일럿식 "점수 0 / 동점" 정의가 맞지 않았다.
   대신 규칙 경로 0 + FAQ 에이전트가 no_match/not_found + 부분 신호 ≥ 1 일 때만 LLM 분류를 했다.
   지금 답이 나가는 질문은 경로가 하나도 바뀌지 않는다. 캐시가 VECTOR 성공 경로에만 있어 "LLM 분류는 캐시 뒤"가 저절로 지켜졌다.
4. **가드 순서를 그대로 지키려고 사기 가드를 앞단이 아니라 라우터 규칙으로 두었다.**
   양식은 fraud 를 pre_guard 로 두지만, 전환 전 코드는 상품 추천을 사기 가드보다 먼저 본다.
5. **DB 쓰기를 finalize 한 곳으로 모으고, 기존 SQL 문자열을 그대로 재사용했다.**
   메시지·LLM 로그·실행 기록을 같은 연결·트랜잭션에서 쓴다. LLM 로그와 실행 기록은 SAVEPOINT 로 감싸 실패해도 답은 나간다.
   `RUN_ID`·`STEP_ID` 는 실행 기록이 켜져 있을 때만 컬럼 끝에 붙였다.
6. **asyncpg 프로젝트의 읽기 전용 강제.**
   SQLAlchemy 이벤트 대신 `conn.transaction(readonly=True)`(PG 가 막음)와 `fetch/fetchrow/fetchval` 만 있는 래퍼(SELECT/WITH 외 거절, 쓰기 CTE 거절)를 겹쳐 썼다.
   기존 함수(`fetch_products`, `follow_up_questions`)에는 선택 인자 `conn=None` 만 더했다.
7. **시작할 때 새 테이블·컬럼을 확인해 없으면 기록만 끄게 했다.**
   라이브 DB 마이그레이션은 사용자가 따로 하므로, 적용 전에 배포돼도 동작이 같아야 했다.
8. **격리 스택에서 잰 덕분에 메인 스택을 건드리지 않았다.**
   로컬 메인 스택이 돌고 있었고 `container_name` 이 고정이라 같이 띄울 수 없었다.
   compose 프로젝트 `daon-agent`(별도 pg·kafka·phoenix)에 로컬 DB pg_dump 를 복원하고, 전/후 백엔드를 번갈아 하나씩만 띄웠다(자동이체 워커가 같은 DB 에서 두 번 돌지 않게).

## 2. 막힌 점

1. **기본 모델 3개가 모두 죽어 있었다.**
   - Groq `llama-3.1-8b-instant`: 2026-08-16 종료, 404
   - Mistral: 계정 결제 미설정, 402. 모델 `open-mistral-7b` 도 2025-03-30 종료
   - HF: 모델 이름이 `meta-llama/Meta-Llama-3.1-8B-Instruct` → `meta-llama/Llama-3.1-8B-Instruct` 로 바뀌어 400, 이후 크레딧 402
   - 그래서 전환 전 코드는 VECTOR 답이 전부 "관련 약관 [제목] 을 확인하세요."였다. 관리자 챗봇은 VECTOR 질문 10/12 가 500(아래 3) 이었다.
   - 전환 전 기준선을 "그대로(before_A)"와 "모델 이름만 바꾼 것(before_B)" 두 가지로 쟀다.
2. **Groq 무료 한도.** 분당 8,000토큰·하루 1,000요청 + **하루 토큰 200,000(TPD) — 응답 헤더에 안 나옴**. 마지막 전후 짝 측정은 하루 토큰을 다 써서 LLM 지연을 다시 재지 못했다. 답변 평가가 답마다 LLM 4번을 더 불러, 몰아서 보내면 한도에 걸렸다. 측정 스크립트에 `--pace`(LLM 경로 뒤에만 쉼)를 넣었다.
3. **기존 결함 B1** — ADMIN 은 TERMS 가 없어도 VECTOR 로 가는데, LLM 이 실패하면 `top_terms['QUESTION']` 에서 TypeError(500). 결정에 따라 첫 후보 제목으로 대체 문구를 내게 고쳤다.
4. **기존 결함 B2** — 토큰을 전역 `_LAST_USAGE` 에 담아, 동시 요청·평가 task 사이에 값이 섞일 수 있었다. 콜백·호출 결과의 usage 로 바꿨다.
5. **기존 테스트 16/25 실패.** 마스킹 규칙을 바꾼 커밋(13b758f)이 테스트 기대값을 안 고쳤다. 새 규칙에 맞췄다.
6. **Git Bash 경로 변환.** `docker exec … -f /tmp/x` 가 `C:/…/Temp/x` 로 바뀜 → `MSYS_NO_PATHCONV=1`(기준 문서 9장 그대로).
7. **파일 줄바꿈(CRLF).** 저장소가 `core.autocrlf` 라 python 문자열 치환이 `\n` 기준으로 안 맞는 파일이 있었다. 여러 줄 치환은 편집 도구로 했다.
9. **Phoenix LangChain 계측이 조용히 실패했다.**
   langchain-core 1.x 가 끌어온 langsmith 0.16 의 `RunTree` 가 기존 고정 pydantic 2.9 에서 `Path` 전방 참조를 못 풀었다.
   그래서 OpenInference 콜백이 전부 `RunTree is not fully defined` 로 실패했다. 응답은 정상이라 로그를 보기 전엔 몰랐다.
   계측 전에 `RunTree.model_rebuild(_types_namespace={"Path": pathlib.Path})` 로 해결했다(pydantic 은 올리지 않음).
   또 LLM 호출 run_name 에 "agent" 가 들어가면 Phoenix 가 LLM 이 아니라 AGENT span 으로 분류한다 → `llm.<제공사>`.
10. **가짜 DB 테스트는 SQL 오류를 못 잡는다.** 백오피스 사용량 쿼리가 `ORDER BY in_tok + out_tok`(별칭을 식에 사용)로 PG 에서 500 이었다.
    화면을 실제로 띄워 보고서야 알았다. 실제 PG 로 저장 → 조회를 끝까지 도는 테스트(`TEST_PG_DSN`)를 더했다. 빈 DB(CI 조건)에서도 돈다.
11. **측정 중에 다른 무거운 작업을 돌리면 안 된다.** 첫 전환 후 측정을 새 Dockerfile 빌드(pip 설치)와 동시에 돌려 LLM 없는 경로가 +40ms 로 나왔다.
    서버 없이 일회용 컨테이너로 스크립트만, 전/후를 번갈아 다시 쟀다. 측정 스크립트가 서버와 달리 실행 기록 테이블 확인(check_schema)을 안 해서
    처음엔 기록 저장 비용이 빠진 채 쟀던 것도 고쳤다.
13. **라이브 배포 뒤 관리자 화면 전체가 500.** frontend-admin 이미지는 mermaid 를 넣어 새로 빌드했지만, compose 가 `/app/node_modules` 를 익명 볼륨으로 붙여
    `docker compose up` 으로 다시 만든 컨테이너가 옛 node_modules(mermaid 없음)를 물려받았다. `up -d -V`(익명 볼륨 새로 만들기)로 해결.
    배포 확인 항목에 백엔드만 넣고 관리자 화면을 실제로 열어 보지 않아 사흘 뒤에야 알았다.
14. **요청 안에서 처음 import 하면 서버 전체가 멈춘다.** 제공사 패키지(`langchain_openai`·`langchain_anthropic`)를 함수 안에서 불러오게 뒀더니,
    첫 요청이 import 에 20~40초를 쓰는 동안 이벤트 루프가 막혀 토큰 갱신 같은 다른 요청까지 44초를 기다렸다. 모듈 맨 위에서 불러오게 바꿔 시작할 때 한 번만 쓰게 했다.
15. **생각 수준(effort)은 모델마다 받는 값이 다르다.** `claude-haiku-5-5` 는 effort 를 받지 않는다(LangChain 모델 정보 `reasoning_effort_levels` 가 없음).
    모두에게 보내면 400 이 난다. 모델 정보에 그 값이 있을 때만 보내고, 요청 본문을 실제로 만들어 보는 테스트를 넣었다.
16. **"키가 있다"와 "쓸 수 있다"는 다르다.** 같은 OpenAI 키로 `gpt-6-luna` 는 되고 `gpt-6.2-sol` 은 429 "no credits remaining" 이었다.
    429 를 요청 한도로만 보면 틀린다 — 본문에 credit·quota·billing 이 있으면 크레딧 부족으로 먼저 분류한다.
17. **첫 질문은 임베딩 모델을 불러오느라 4분 걸렸다(로컬 콜드 스타트).** 관리자 화면 프록시가 먼저 끊어 500 을 보였지만 답은 정상으로 저장됐다.
    라이브는 HF 캐시를 컨테이너에 미리 넣어 두므로 같은 문제는 없지만, 로컬 확인 때는 첫 요청을 한 번 미리 보내 두는 게 낫다.
18. **호출 기록 원문은 "누가 물었나"가 아니라 "누구 내용이 프롬프트에 들어갔나"로 갈라야 한다.** 답변 평가·이상거래 설명은 시스템이
    돌리지만(`USER_TYPE=system`) 프롬프트에는 회원 질문·거래가 들어간다. 사용자 구분으로만 가르면 자동 작업 칸에 회원 원문이 남는다.
    실행에 `content_owner` 를 따로 두고, 평가는 부모 채팅의 주인을, 이상거래 설명은 고객 번호(데모/회원)를, FAQ 초안은 회원으로 넘겼다.
19. **가짜 DB 테스트는 SQL 인자 형 오류도 못 잡는다(10번 재발).** 실행 id 로 거를 때 기간 조건을 빼면서 `$1` 인자만 남겨
    PG 가 "could not determine data type of parameter $1" 로 실패했다. 화면을 열어 보고서야 알았다. 조회 SQL 마다 실제 PG 테스트
    (`test_ai_call_log_pg.py`)를 같이 넣는다.
20. **PowerShell 로 SQL 파일을 넣으면 줄끝 한글 주석이 다음 줄을 먹는다.** `Get-Content` 기본 인코딩으로 db/32 를 넣었더니
    `CREATE TABLE` 안의 `-- 한글 주석` 뒤 줄바꿈이 깨져 `"AGENT_ID"` 칸이 빠진 채 표가 만들어졌고, 다시 넣어도 `IF NOT EXISTS` 라 고쳐지지 않았다.
    칸 설명은 `COMMENT ON` 으로만 달고, 빠질 수 있는 칸은 `ADD COLUMN IF NOT EXISTS` 를 한 번 더 둔다. 넣을 때는 bash 리다이렉트나 `-Encoding utf8`.
12. **테스트 끝에 남은 백그라운드 task.** 답변 평가 `create_task` 가 루프 종료 뒤 contextvar reset 에서 `ValueError` 를 냈다. 테스트에서는 평가 task 를 기록만 하게 바꾸고, `use_trace` 의 reset 을 감쌌다.

## 3. 기준 문서(AGENT_STANDARD.md · templates)에 고칠 점

1. **"애매함" 정의의 대안을 적어 주세요.** 라우터가 키워드 점수가 아니라 가드 정규식인 프로젝트는 "규칙 경로 0 + 기능 에이전트가 근거 부족으로 끝남 + 부분 신호"처럼 결과 기반으로 정의하는 편이 경로를 안 바꿉니다.
2. **양식 agents.yaml 의 `pre_guards` 에 fraud 가 있는데**, 기존 가드 순서가 다르면 앞단으로 올리면 안 된다는 주의를 적어 주세요.
3. **기준선 단계에 "기본 모델이 실제로 응답하는지 1회 호출로 확인"을 넣어 주세요.** 다온뱅크는 세 제공사 모두 실패 중이었는데 로그만으로는 알 수 없었습니다.
4. **무료 한도 대응.** 평가셋 실행 시 분당·하루 한도를 먼저 확인하고 쉬는 시간을 두라는 줄을 6장 ②에 넣어 주세요(답변 평가처럼 요청당 LLM 을 여러 번 부르는 기능이 있으면 특히).
5. **asyncpg(SQLAlchemy 아님) 읽기 전용 방법**을 2장에 적어 주세요: `transaction(readonly=True)` + 읽기 메서드만 있는 래퍼.
6. **기록 테이블 이름 규칙.** 프로젝트에 대문자 따옴표 테이블 규칙(`"AI_LLM_CALL_LOG"`)이 있으면 그 규칙을 따른다고 적어 주세요(다온뱅크는 `AI_AGENT_RUN` / `AI_AGENT_STEP`).
7. **`agent_runs.parent_run_id` 를 양식에 넣어 주세요.** 답변 평가처럼 응답 뒤 비동기로 도는 에이전트는 채팅 실행이 저장된 뒤라 같은 run 에 끼울 수 없습니다.
8. **3장 패키지 주의에 추가:** langchain-core 1.x + 기존 pydantic 2.9 고정이면 langsmith `RunTree` 미정의 오류로 OpenInference 계측이 조용히 실패한다. 설치 뒤 Phoenix 에 CHAIN/LLM span 이 실제로 생기는지 확인하는 단계를 넣어 주세요.
9. **7장 완료 조건 3에 "백오피스 조회 SQL 을 실제 DB 로 한 번 이상 실행하는 테스트"를 넣어 주세요.** 가짜 DB·sqlite 로는 PG 문법 오류가 안 잡힙니다.
10. **6장 ④ 전후 비교에 "측정하는 동안 같은 PC 에서 빌드·설치 같은 무거운 작업 금지"를 적어 주세요.**
11. **테스트 커밋 정책 충돌.** 사용자 메모리에 "테스트 파일은 커밋하지 않음"이 있으면 7장 3번과 부딪힙니다. 어느 쪽이 우선인지 1단계 결정 항목으로 고정해 주세요.
