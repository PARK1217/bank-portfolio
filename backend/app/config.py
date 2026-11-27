from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    DATABASE_URL: str
    JWT_SECRET: str
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 30  # 은행 도메인 표준 idle. 프론트엔드 카운트다운과 일치.
    CORS_ORIGINS: str = "http://localhost:3001"

    # LLM API — `groq` 우선(가이드 §0 Llama 3.1 호환), `mistral`/`huggingface` fallback.
    # 모든 키 비어있으면 챗봇은 키워드 기반 답변만 사용 (가이드 §3.7 환각 방지 그대로).
    LLM_PROVIDER: str = "groq"
    GROQ_API_KEY: str = ""
    MISTRAL_API_KEY: str = ""
    HUGGINGFACE_API_KEY: str = ""

    # 에이전트 구조 (config/agents.yaml 과 함께 읽음). 제공사 순서는 위 LLM_PROVIDER 를 그대로 씀.
    # 수준별 모델: "제공사:모델,제공사:모델" 목록. 제공사 없이 이름만 쓰면 체인의 모든 제공사에 같은 이름. 비면 제공사 기본값.
    AGENT_MODEL_FAST: str = ""
    AGENT_MODEL_BALANCED: str = ""
    AGENT_MODEL_TOP: str = ""
    AGENT_CONFIG_PATH: str = ""
    AGENT_RECURSION_LIMIT: int = 25
    # 기본 꺼짐: 운영 .env 에 값이 없어도 전환 전과 같은 동작. 평가 후 .env 에서 1 로 켬.
    ROUTER_LLM_FALLBACK: bool = False
    ROUTER_LLM_TIMEOUT_SEC: float = 5.0  # 켰을 때 라우터 LLM 분류에만 쓰는 짧은 타임아웃
    AGENT_TRACE_ENABLED: bool = True   # False 면 실행 기록(AI_AGENT_RUN/STEP)을 남기지 않음
    LLM_PRICE_PATH: str = ""
    USD_KRW_RATE: float | None = None  # 확인한 환율. 비우면 비용 NULL("단가 확인 필요")

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=True)

    @field_validator("USD_KRW_RATE", mode="before")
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
