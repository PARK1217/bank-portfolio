# 다온뱅크 · Claude 작업 규칙

## 에이전트 구조
- 기준 문서: `D:\agent-prompt\agent-standard\AGENT_STANDARD.md` — 에이전트 구조를 고칠 때 먼저 읽고 그대로 따릅니다.
- 구성: `backend/config/agents.yaml`(에이전트·도구·끝내는 기준·max_steps·forbidden_tools), 단가 `backend/config/llm_prices.yaml`
- LLM 키는 OpenAI·Anthropic 두 개만. 작업 종류별 1·2순위·사용자 모델은 관리자 화면(AI 모델) → `AI_APP_SETTING`(db/31). 저장은 `AI_SETTINGS_ADMINS` 사번만
- 비용은 달러(`COST_USD`)로 저장, 원화는 ECOS 환율로 화면에서. 하루 상한 `AI_DAILY_BUDGET_USD`
- 그래프는 `backend/app/agents/graph.py` 한 파일. 노드는 `nodes.py`, 라우터 규칙은 `router.py`, 도구는 `tools.py`(읽기 전용만)
- 전환 기록: `docs/agent-migration/before.md`, `after.md`, `lessons.md`

## 브랜치·배포
- 에이전트 전환 작업 브랜치는 `dev`(워크트리). 단계마다 커밋
- push·PR·배포·main 병합은 하지 않음 (사용자가 직접). 라이브 데모(daon.chobihome.site)는 main 에서 돈다
- 라이브 DB 에 `db/30_agent_trace.sql` 을 먼저 적용해야 실행 기록이 켜짐(안 해도 동작은 같음). AI 호출 기록은 `db/32_ai_call_log.sql`

## 절대 지킬 것
- `.env` 값 출력·커밋 금지. 새 변수는 `backend/.env.example` 에 이름만
- 이 폴더 밖의 파일 수정 금지
- 다음 함수는 에이전트 도구에 넣지 않음(agents.yaml `forbidden_tools`, 테스트가 검사):
  이체(`execute_transfer`, 정산 핸들러), 자동이체(`create_auto_transfer`, `tick_once`), 대출(`apply_loan`, `execute_loan`,
  `predict_and_persist`, `human_review`), 계좌·고객 상태 변경, FAQ 승인·반려, 알림 발송, 토큰 발급, 캐시 쓰기
- 도구는 `readonly_conn()` 으로만 DB 에 닿는다(쓰기 SQL·`execute(` 금지)
- 챗봇 응답 문구·tier·intent 를 바꾸면 `tests/test_chat_send_paths.py` 와 `scripts/eval_chat_paths.py compare` 로 확인
- 실제 고객·금융 데이터는 기록하지 않음. 실행 기록에는 가린 200자 요약만(`agents/tracing.py summarize`)
- AI 호출 기록(`agents/calllog.py`): 데모·관리자·자동 작업만 가린 원문 30일, 회원 내용이 든 호출은 숫자·구조만. 새 AI 작업은 `run_single(content_owner=...)` 로 내용 주인을 넘길 것. 원문은 ADMIN 만 열람

## 명령어
- 테스트(도커): `docker run --rm -v <repo>/backend:/src -w /src <백엔드 이미지> sh -c "pip install -r requirements-dev.txt && python -m pytest -q"`
  - PG 읽기 전용 검사까지: `-e TEST_PG_DSN=postgresql://bank:bank1234@<pg>:5432/bank`
- 검색 평가: `docker compose exec backend python -m app.scripts.eval_rag`
- 경로 평가: `docker compose exec backend python -m app.scripts.eval_chat_paths run --out /app/data/eval/paths.jsonl --pace 40`
  (LLM 은 OpenAI·Anthropic 유료 키 — 하루 상한 `AI_DAILY_BUDGET_USD` 에 걸리지 않게 `--pace` 로 쉬고, 실행 전 오늘 사용액 확인)
- 비교: `python -m app.scripts.eval_chat_paths compare A.jsonl B.jsonl`
- 관리자 화면: `cd frontend-admin && npx tsc --noEmit && npm run build`

## 보고
- 모든 보고는 한국어
