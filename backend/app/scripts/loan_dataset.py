"""대출 자동 승인 학습용 데이터셋 — 실측 연체/부도 데이터 2종.

피처 6개 — 모두 본 서비스에서 수집 가능한 항목.

학습셋 = **실제 결과 라벨**만 사용 (합성 라벨 순환 누수 제거):
    - UCI German Credit (id=144, 1,000건) — 대출 신청 good/bad credit 실측 라벨
    - Give Me Some Credit (Kaggle, 150,000건) — 2년 내 심각한 연체(부도) 실측 라벨.
      실제 월소득·부채비율·연체횟수를 담고 있어 우리 6피처에 카드 데이터보다 잘 맞는다.

처음엔 합성 9,000건의 라벨을 같은 6피처 룰로 만들어(`generate_synthetic`) 모델이 그 수식을
역산 → AUC 0.99 가 부풀려지는 순환 누수가 있었다. 실측 라벨로 바꾸니 AUC 가 0.86 으로
내려갔다(누수 제거). 그 다음엔 대만 신용카드 부도(UCI 350)를 썼는데, 카드 한도로 연봉을,
납입액으로 예금을 억지 추정해야 해서 도메인이 안 맞았다. Give Me Some Credit 으로 바꾸면
월소득·부채비율이 원본에 그대로 있어 추정 억지가 deposit_balance 하나로 줄어든다.
`generate_synthetic` 은 누수 사례 기록용으로만 남기고 학습에 쓰지 않는다.

출력 스키마 (피처 6개 + 라벨 1개):
    credit_score        : int    300~950  — CREDIT_INFO_REPORT
    overdue_days_24m    : int    24개월 누적 연체일수 — LOAN_REPAY_HISTORY + 신용조회
    overdue_ratio       : float  [0, 1] (연체 회차 / 총 상환 회차) — 자체 계산
    deposit_balance     : int    예금 잔액 합계 — ACCOUNT.BALANCE
    annual_income       : int    연봉 (KRW) — INDIVIDUAL_PARTY.ANNUAL_INCOME
    request_ratio       : float  신청금액 / 권장한도 (0.1~5.0)
    label               : int    1=승인(정상) / 0=반려(부도)
"""

from __future__ import annotations

import io
import os
import urllib.request

import numpy as np
import pandas as pd

# Give Me Some Credit 원본(Kaggle 경진대회 cs-training.csv) 공개 미러 + 로컬 캐시.
_GMSC_URL = "https://raw.githubusercontent.com/vivekkalyan/give-me-some-credit/master/cs-training.csv"
_GMSC_CACHE = "/app/data/loan/cs-training.csv"
_USD_KRW = 1300  # 달러 표기 소득을 한국 원화 스케일로 맞춤 (서빙 피처가 KRW 라 분포 정합용)


def compute_credit_score(overdue_days_24m, overdue_ratio, annual_income):
    """credit_score 단일 공식 — train/serve skew 제거.

    학습(loan_dataset)·서빙(loan_decision.extract_features) 양쪽이 **이 함수 하나**를
    같은 입력으로 호출한다. 입력은 두 곳에서 동일하게 계산되는 피처만 사용:
        overdue_days_24m  : 24개월 누적 연체일수
        overdue_ratio     : 연체 비율 [0,1]
        annual_income     : 연봉(KRW)
    이전엔 학습(연체·한도소진 기반)과 서빙(등급 base 기반)이 다른 공식이라, 모델이 가장
    의존하는 피처가 양쪽에서 다른 의미였다(docs/ml-loan-guide.md §7 누수 3).

    스칼라/pandas Series 모두 동작 (np.clip 벡터화).
    """
    score = (
        720
        - overdue_days_24m * 0.45
        - overdue_ratio * 180
        + (annual_income / 10_000_000) * 8
    )
    return np.clip(score, 300, 950)


# ---------------------------------------------------------------------------
# UCI German Credit — 1,000 행
# ---------------------------------------------------------------------------

def load_uci_german_credit() -> pd.DataFrame:
    """UCI Statlog (German Credit Data) → 본 프로젝트 피처 6개 형식 매핑."""
    from ucimlrepo import fetch_ucirepo

    raw = fetch_ucirepo(id=144)
    X = raw.data.features.copy()
    y = raw.data.targets.copy()

    # 참고: https://archive.ics.uci.edu/dataset/144/statlog+german+credit+data
    cols = X.columns.tolist()
    def col(i):
        return cols[i - 1] if i - 1 < len(cols) else cols[0]

    df = pd.DataFrame()

    # 연체일수 — 신용이력에서 추정.
    overdue_map = {"A30": 0, "A31": 0, "A32": 5, "A33": 45, "A34": 90}
    df["overdue_days_24m"] = X[col(3)].map(overdue_map).fillna(0).astype(int)
    df["overdue_ratio"] = (df["overdue_days_24m"] / 720).clip(0, 1).round(3)

    # 예금 잔액 — 저축계좌 등급의 중앙값 환산 (1 DM ≈ 700 KRW).
    savings_amt = X[col(6)].map({
        "A61": 50_000,
        "A62": 300_000,
        "A63": 700_000,
        "A64": 1_500_000,
        "A65": 3_000_000,
    }).fillna(100_000).astype(int)
    df["deposit_balance"] = savings_amt

    # 연봉 — UCI 의 현 직장 근속 + 직업 등급으로 추정 (한국 평균 환산).
    employment_income = X[col(7)].map({
        "A71": 0,             # 무직
        "A72": 24_000_000,    # < 1년 (신입)
        "A73": 36_000_000,    # 1~4년
        "A74": 55_000_000,    # 4~7년
        "A75": 80_000_000,    # 7년+
    }).fillna(30_000_000)
    job_multiplier = X[col(17)].map({
        "A171": 0.6,   # 비숙련 비거주
        "A172": 0.8,   # 비숙련 거주
        "A173": 1.0,   # 숙련
        "A174": 1.5,   # 고숙련·간부
    }).fillna(1.0)
    df["annual_income"] = (employment_income * job_multiplier).round().astype(int)

    # 신용점수 — 공유 공식(연체·소득)으로 통일 (서빙과 동일, skew 제거).
    df["credit_score"] = compute_credit_score(
        df["overdue_days_24m"], df["overdue_ratio"], df["annual_income"]
    ).round().astype(int)

    # 신청금액 비율 — 신용액(DM→KRW) / 권장한도(신용점수×10만 추정).
    credit_amt = pd.to_numeric(X[col(5)], errors="coerce").fillna(2000) * 700
    recommended = df["credit_score"] * 100_000
    df["request_ratio"] = (credit_amt / recommended).clip(0.1, 5.0).round(3)

    # 라벨 — UCI: 1=good(승인), 2=bad(반려) → 1/0 정규화.
    target_col = y.columns[0]
    df["label"] = (y[target_col].astype(int) == 1).astype(int)

    df["_source"] = "UCI"
    return df


# ---------------------------------------------------------------------------
# Give Me Some Credit — 150,000 행 (실측 연체/부도 라벨)
# ---------------------------------------------------------------------------

def _load_gmsc_raw() -> pd.DataFrame:
    """cs-training.csv 로드 — 로컬 캐시 우선, 없으면 공개 미러에서 다운로드 후 캐시."""
    if os.path.exists(_GMSC_CACHE):
        return pd.read_csv(_GMSC_CACHE, index_col=0)
    req = urllib.request.Request(_GMSC_URL, headers={"User-Agent": "Mozilla/5.0"})
    data = urllib.request.urlopen(req, timeout=60).read()
    os.makedirs(os.path.dirname(_GMSC_CACHE), exist_ok=True)
    with open(_GMSC_CACHE, "wb") as f:
        f.write(data)
    return pd.read_csv(io.BytesIO(data), index_col=0)


def load_give_me_some_credit() -> pd.DataFrame:
    """Give Me Some Credit (Kaggle 150k) → 6피처 + 실측 부도 라벨.

    라벨 `SeriousDlqin2yrs` = 2년 내 90일+ 심각한 연체 여부(실제 결과). 원본에 **실제 월소득·
    부채비율·연체 횟수**가 있어 카드 데이터보다 우리 도메인(대출 연체)에 가깝다.
    추정(proxy)이 필요한 건 deposit_balance 하나뿐 — 공개 신용데이터엔 예금잔액이 없어
    월소득 몇 달치로 대신한다(나머지는 원본값 직접 사용).

    원본 컬럼:
        SeriousDlqin2yrs                      라벨 (1=심각연체 / 0=정상)
        RevolvingUtilizationOfUnsecuredLines  무담보 한도 소진율
        age, NumberOfDependents
        NumberOfTime30-59 / 60-89 / 90DaysLate  구간별 연체 횟수
        DebtRatio                             부채상환비율 (월부채/월소득)
        MonthlyIncome                         월소득 (USD, ~20% 결측)
        NumberOfOpenCreditLinesAndLoans       보유 신용/대출 건수
    """
    df_raw = _load_gmsc_raw()

    d30 = df_raw["NumberOfTime30-59DaysPastDueNotWorse"].clip(0, 20)
    d60 = df_raw["NumberOfTime60-89DaysPastDueNotWorse"].clip(0, 20)
    d90 = df_raw["NumberOfTimes90DaysLate"].clip(0, 20)
    open_lines = df_raw["NumberOfOpenCreditLinesAndLoans"].clip(0, 60)
    income_m = df_raw["MonthlyIncome"].fillna(df_raw["MonthlyIncome"].median()).clip(0, None)
    util = df_raw["RevolvingUtilizationOfUnsecuredLines"].clip(0, 2)
    debt = df_raw["DebtRatio"].clip(0, 5)

    df = pd.DataFrame()
    # 구간 연체 횟수 → 가중 일수 환산(30-59→45일, 60-89→75일, 90+→120일), 상한 720.
    df["overdue_days_24m"] = (d30 * 45 + d60 * 75 + d90 * 120).clip(0, 720).astype(int)
    # 연체 빈도 — 연체 건수 / 보유 신용건수.
    df["overdue_ratio"] = ((d30 + d60 + d90) / (open_lines + 1)).clip(0, 1).round(3)
    # 연봉 — 실제 월소득 × 12, KRW 스케일 환산(서빙 피처가 KRW). 극단 이상치 상한.
    df["annual_income"] = (income_m * 12 * _USD_KRW).clip(0, 300_000_000).round().astype(int)
    # 신용점수 — 공유 공식(연체·소득)으로 통일 (서빙과 동일, skew 제거).
    df["credit_score"] = compute_credit_score(
        df["overdue_days_24m"], df["overdue_ratio"], df["annual_income"]
    ).round().astype(int)
    # 예금잔액 — 공개셋에 없어 월소득 3개월치를 유동성 proxy 로(유일한 추정 피처).
    df["deposit_balance"] = (income_m * 3 * _USD_KRW).clip(0, 200_000_000).round().astype(int)
    # 신청액 비율 — 부채상환비율(월부채/월소득)을 그대로.
    df["request_ratio"] = debt.clip(0.1, 5.0).round(3)

    # 라벨 — SeriousDlqin2yrs=1(연체) → 0(반려), 0(정상) → 1(승인).
    df["label"] = (df_raw["SeriousDlqin2yrs"].astype(int) == 0).astype(int)
    df["_source"] = "GMSC"
    return df


# ---------------------------------------------------------------------------
# 합성 데이터 — N 행  ⚠️ 순환 누수 때문에 학습에는 미사용 (교훈용 보존)
# ---------------------------------------------------------------------------

def generate_synthetic(n: int = 9000, seed: int = 42) -> pd.DataFrame:
    """한국 페르소나 분포 기반 합성 데이터 — 6개 피처 + 룰 기반 라벨.

    ⚠️ **순환 누수 주의** — 라벨이 아래 logit(6피처의 결정론적 함수)으로 만들어져,
    같은 6피처로 학습한 모델이 이 수식을 역산한다 → AUC 가 비현실적으로 부풀려짐.
    P0 개선 후 `build_training_set` 은 이 함수를 **쓰지 않는다**. 교훈 보존용으로만 남김
    (docs/ml-loan-guide.md §7 누수 1).
    """
    rng = np.random.default_rng(seed)

    credit_score = rng.normal(680, 80, n).clip(300, 950).astype(int)
    overdue_days_24m = rng.gamma(2.0, 5.0, n).clip(0, 720).astype(int)
    overdue_ratio = (overdue_days_24m / 720).round(3)
    deposit_balance = rng.lognormal(14.5, 1.2, n).astype(int)        # 평균 ~2M
    annual_income = rng.lognormal(17.5, 0.5, n).astype(int)          # 평균 ~40~50M
    request_ratio = rng.gamma(2.0, 0.4, n).clip(0.1, 5.0).round(3)

    # 라벨 룰 — 6개 피처로 logit 산출.
    score_part = (credit_score - 500) / 450.0 * 100.0
    overdue_part = -overdue_days_24m * 0.4
    asset_part = np.log1p(deposit_balance) / 20.0 * 25.0
    income_part = np.log1p(annual_income) / 20.0 * 35.0              # 연봉 영향 큼
    request_penalty = -np.maximum(request_ratio - 1.0, 0) * 15.0

    logit = (
        score_part + overdue_part + asset_part + income_part + request_penalty - 80.0
    ) / 10.0
    prob_approve = 1.0 / (1.0 + np.exp(-logit))
    prob_approve = np.clip(prob_approve + rng.normal(0, 0.05, n), 0.0, 1.0)
    label = (prob_approve > 0.5).astype(int)

    df = pd.DataFrame({
        "credit_score": credit_score,
        "overdue_days_24m": overdue_days_24m,
        "overdue_ratio": overdue_ratio,
        "deposit_balance": deposit_balance,
        "annual_income": annual_income,
        "request_ratio": request_ratio,
        "label": label,
        "_source": "SYNTHETIC",
    })
    return df


# ---------------------------------------------------------------------------
# 페르소나 9명 — sanity check 검증 셋 (가입 시드 ANNUAL_INCOME 그대로)
# ---------------------------------------------------------------------------

def persona_sanity_set() -> pd.DataFrame:
    """본 프로젝트 5+4 페르소나 — INDIVIDUAL_PARTY.ANNUAL_INCOME 시드값 그대로."""
    rows = [
        # P-001 박철수 — 다온테크 72M, VIP
        {"name": "박철수", "credit_score": 820, "overdue_days_24m": 0,
         "overdue_ratio": 0.0, "deposit_balance": 18_000_000,
         "annual_income": 72_000_000, "request_ratio": 0.5,
         "expected_label": 1},
        # P-002 김영희 — 프리랜서 32M
        {"name": "김영희", "credit_score": 720, "overdue_days_24m": 0,
         "overdue_ratio": 0.0, "deposit_balance": 2_000_000,
         "annual_income": 32_000_000, "request_ratio": 0.6,
         "expected_label": 1},
        # P-003 최지영 — 10세 미성년 (신청 자체 부적격, 부득이 데이터에 넣음)
        {"name": "최지영", "credit_score": 400, "overdue_days_24m": 0,
         "overdue_ratio": 0.0, "deposit_balance": 1_000_000,
         "annual_income": 0, "request_ratio": 1.2,
         "expected_label": 0},
        # P-004 김연체 — 자영업 28M, 30일+ 연체
        {"name": "김연체", "credit_score": 480, "overdue_days_24m": 120,
         "overdue_ratio": 0.166, "deposit_balance": 10_000,
         "annual_income": 28_000_000, "request_ratio": 1.5,
         "expected_label": 0},
        # P-005 김미선 — 두리테크 대표 96M, VIP
        {"name": "김미선", "credit_score": 780, "overdue_days_24m": 0,
         "overdue_ratio": 0.0, "deposit_balance": 50_000_000,
         "annual_income": 96_000_000, "request_ratio": 0.6,
         "expected_label": 1},
        # P-006 한도현 — 직장인 50M
        {"name": "한도현", "credit_score": 740, "overdue_days_24m": 0,
         "overdue_ratio": 0.0, "deposit_balance": 8_000_000,
         "annual_income": 50_000_000, "request_ratio": 0.7,
         "expected_label": 1},
        # P-007 John Smith — 외국인 45M
        {"name": "JohnSmith", "credit_score": 680, "overdue_days_24m": 0,
         "overdue_ratio": 0.0, "deposit_balance": 5_000_000,
         "annual_income": 45_000_000, "request_ratio": 0.9,
         "expected_label": 1},
        # P-008 송은행 — 직장인 50M, 모든 우대 충족
        {"name": "송은행", "credit_score": 800, "overdue_days_24m": 0,
         "overdue_ratio": 0.0, "deposit_balance": 12_000_000,
         "annual_income": 50_000_000, "request_ratio": 0.4,
         "expected_label": 1},
        # P-009 두리테크 — 법인 매출 가정 80M
        {"name": "두리테크", "credit_score": 720, "overdue_days_24m": 0,
         "overdue_ratio": 0.0, "deposit_balance": 80_000_000,
         "annual_income": 80_000_000, "request_ratio": 0.8,
         "expected_label": 1},
    ]
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# 통합
# ---------------------------------------------------------------------------

def build_training_set(use_synthetic: bool = False, n_synthetic: int = 9000) -> pd.DataFrame:
    """실측 라벨 학습셋 = UCI German(1k) + Give Me Some Credit(150k).

    `use_synthetic=True` 면 옛 순환-합성 데이터도 섞는다(비교·재현용, 기본 False).
    학습은 실측 라벨만 쓴다.
    """
    german = load_uci_german_credit()
    gmsc = load_give_me_some_credit()
    frames = [german, gmsc]
    if use_synthetic:
        frames.append(generate_synthetic(n=n_synthetic))
    return pd.concat(frames, axis=0, ignore_index=True)


if __name__ == "__main__":
    df = build_training_set()
    print(f"통합 행 수: {len(df)}")
    print(f"소스 분포: {df['_source'].value_counts().to_dict()}")
    print(f"라벨 분포 (승인:1 / 반려:0): {df['label'].value_counts().to_dict()}")
    print()
    print("=== 컬럼 통계 ===")
    print(df.describe(include="all").T[["count", "mean", "min", "max"]])