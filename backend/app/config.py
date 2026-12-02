from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    DATABASE_URL: str
    JWT_SECRET: str
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 30  # 은행 도메인 표준 idle. 프론트엔드 카운트다운과 일치.
    CORS_ORIGINS: str = "http://localhost:3001"

    # LLM API — OpenAI · Anthropic 두 키만 씀. 기본 순서 Anthropic → OpenAI, 관리자 화면(AI 모델)에서 작업 종류별로 바꿈.
    # 두 키가 모두 비어 있으면 챗봇은 LLM 없는 경로(FAQ 본문·약관 제목 안내)만 씀 (가이드 §3.7 환각 방지 그대로).
    OPENAI_API_KEY: str = ""
    ANTHROPIC_API_KEY: str = ""
    # 새 제공사는 생각(reasoning) 정도를 고를 수 있음 — 짧은 상담 답이라 low
    LLM_REASONING_EFFORT: str = "low"

    # 공개 데모 비용 장치
    AI_DAILY_BUDGET_USD: float | None = None   # 하루(KST) LLM 비용 상한(달러). 닿으면 새 LLM 호출 없이 안내. 비우면 상한 없음
    AI_SETTINGS_ADMINS: str = ""               # 모델 설정을 저장할 수 있는 직원 사번(쉼표). 비우면 아무도 저장 못 함(보기만)

    # 환율 — 한국은행 ECOS(주요국 통화의 대원화환율). 비용은 달러로 저장하고 화면에서 원으로 보여 줌
    ECOS_API_KEY: str = ""

    AGENT_CONFIG_PATH: str = ""
    AGENT_RECURSION_LIMIT: int = 25
    # 기본 꺼짐: 운영 .env 에 값이 없어도 전환 전과 같은 동작. 평가 후 .env 에서 1 로 켬.
    ROUTER_LLM_FALLBACK: bool = False
    ROUTER_LLM_TIMEOUT_SEC: float = 5.0  # 켰을 때 라우터 LLM 분류에만 쓰는 짧은 타임아웃
    AGENT_TRACE_ENABLED: bool = True   # False 면 실행 기록(AI_AGENT_RUN/STEP)을 남기지 않음
    # AI 호출 기록(AI_LLM_CALL_LOG) — 데모·관리자·자동 작업의 가린 원문 보관 일수, 호출당 원문 상한(바이트)
    AI_CALL_TEXT_RETENTION_DAYS: int = 30
    AI_CALL_TEXT_MAX_BYTES: int = 65536
    LLM_PRICE_PATH: str = ""
    USD_KRW_RATE: float | None = None  # ECOS 를 못 받을 때 쓰는 고정 환율. 이것도 없으면 화면은 달러로 표시

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=True, extra="ignore")

    @property
    def settings_admins(self) -> set[str]:
        return {x.strip() for x in self.AI_SETTINGS_ADMINS.split(",") if x.strip()}

    @field_validator("USD_KRW_RATE", "AI_DAILY_BUDGET_USD", mode="before")
    @classmethod
    def _empty_rate_is_none(cls, v):
        # .env.example 의 빈 값(USD_KRW_RATE=)을 그대로 복사해도 숫자 변환 오류가 나지 않게.
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        return v

    @property
    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]


settings = Settings()
