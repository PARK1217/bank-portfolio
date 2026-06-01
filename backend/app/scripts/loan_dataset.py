"""대출 자동 승인 학습용 데이터셋 — UCI 실측 부도 데이터 2종.

가이드 §9.2.6 ML 대출 자동 승인. **피처 6개** — 모두 본 서비스에서 수집 가능한 항목.

학습셋 = **실제 부도 결과 라벨**만 사용 (P0 누수 해소):
    - UCI German Credit (id=144, 1,000건) — good/bad credit 실측 라벨
    - UCI Default of Credit Card Clients (id=350, 30,000건) — 다음달 부도 실측 라벨

이전 버전은 합성 9,000건의 라벨을 같은 6피처 룰로 만들어(`generate_synthetic`)
모델이 그 수식을 역산 → AUC 0.99 가 부풀려지는 **순환 누수**가 있었다(docs/ml-loan-guide.md §7).
실측 부도 라벨로 바꾸면 AUC 가 현실적 0.7대로 내려간다(=누수 제거의 증거).
`generate_synthetic` 은 그 교훈을 남기기 위해 보존하되 **학습에는 쓰지 않는다**.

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

import numpy as np
import pandas as pd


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

    # 신용점수 — 신용이력 + 저축 + 계좌상태 가중합.
    history_score = X[col(3)].map(
        {"A30": 50, "A31": 70, "A32": 60, "A33": 30, "A34": 20}
    ).fillna(50)
    savings_score = X[col(6)].map(
        {"A61": 30, "A62": 45, "A63": 60, "A64": 80, "A65": 70}
    ).fillna(40)
    account_score = X[col(1)].map(
        {"A11": 30, "A12": 50, "A13": 70, "A14": 60}
    ).fillna(40)
    df["credit_score"] = (
        (history_score * 4 + savings_score * 3 + account_score * 3 + 400)
        .round().clip(300, 950).astype(int)
    )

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
# UCI Default of Credit Card Clients — 30,000 행 (실측 부도 라벨)
# ---------------------------------------------------------------------------

def load_uci_credit_default() -> pd.DataFrame:
    """UCI id=350 (Default of Credit Card Clients, 대만 30k) → 6피처 + 실측 부도 라벨.

    원본은 카드 고객의 **다음 달 실제 부도 여부**가 라벨이다 — 합성 룰이 아닌
    진짜 결과(outcome). 그래서 라벨이 우리 6피처로 결정론적으로 복원되지 않아
    AUC 가 현실적 수준(~0.77)으로 나온다 (순환 누수 없음).

    원본 컬럼 (X1~X23, Y):
        X1     LIMIT_BAL  신용한도(NTD)
        X6~X11 PAY_0..6   최근 6개월 상환상태 (-2~-1 정상, 0 리볼빙, 1~9 연체 개월)
        X12~17 BILL_AMT   최근 6개월 청구액
        X18~23 PAY_AMT    최근 6개월 실제 납입액
        Y      default payment next month (1=부도 / 0=정상)

    매핑은 **실제 납입 행동**에서 6피처를 유도 → 부도 결과와의 관계에 자연스런
    불확실성이 남는다 (그래서 모델이 외울 수 없음).
    """
    from ucimlrepo import fetch_ucirepo

    raw = fetch_ucirepo(id=350)
    X = raw.data.features.copy()
    y = raw.data.targets.copy()
    c = X.columns.tolist()  # ['X1', ..., 'X23']

    limit_bal = pd.to_numeric(X[c[0]], errors="coerce").fillna(0)
    pay = X[[c[5], c[6], c[7], c[8], c[9], c[10]]].apply(
        pd.to_numeric, errors="coerce"
    ).fillna(0)
    bill = X[[c[11], c[12], c[13], c[14], c[15], c[16]]].apply(
        pd.to_numeric, errors="coerce"
    ).fillna(0)
    payamt = X[[c[17], c[18], c[19], c[20], c[21], c[22]]].apply(
        pd.to_numeric, errors="coerce"
    ).fillna(0)

    pay_pos = pay.clip(lower=0)
    months_late_sum = pay_pos.sum(axis=1)      # 6개월 누적 연체 개월
    max_late = pay_pos.max(axis=1)             # 최악 연체 개월
    delinquent_months = (pay > 0).sum(axis=1)  # 6개월 중 연체 발생 개월수

    NTD = 43  # NTD → KRW 환산(대략)

    df = pd.DataFrame()
    # 연체 개월 → 일수 환산(×30), 연체 비율은 6개월 중 연체 개월 비율.
    df["overdue_days_24m"] = (months_late_sum * 30).clip(0, 720).astype(int)
    df["overdue_ratio"] = (delinquent_months / 6.0).round(3)
    # 신용점수 — 연체 행동 + 한도 규모로 추정(실 납입행동 기반).
    df["credit_score"] = (
        720 - months_late_sum * 18 - max_late * 22 + (limit_bal // 50_000) * 6
    ).clip(300, 950).astype(int)
    # 예금잔액 proxy — 실제 납입액 평균(보유 유동성 신호) KRW 환산.
    df["deposit_balance"] = (payamt.mean(axis=1) * NTD).round().astype(int)
    # 연봉 proxy — 신용한도(소득 상관) × 환산 × 3.
    df["annual_income"] = (limit_bal * NTD * 3).round().astype(int)
    # 신청액 비율 proxy — 최근 청구액 / 한도(이용률).
    util = bill[bill.columns[0]] / limit_bal.replace(0, np.nan)
    df["request_ratio"] = util.fillna(1.0).clip(0.1, 5.0).round(3)

    # 라벨 — Y=1(부도) → 0(반려), Y=0(정상) → 1(승인).
    target_col = y.columns[0]
    df["label"] = (
        pd.to_numeric(y[target_col], errors="coerce").fillna(0).astype(int) == 0
    ).astype(int)

    df["_source"] = "UCI_CREDIT_DEFAULT"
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
    """실측 부도 라벨 학습셋 = UCI German(1k) + UCI Credit Default(30k).

    `use_synthetic=True` 면 옛 순환-합성 데이터도 섞는다(비교·재현용, 기본 False).
    학습은 실측 라벨만 쓰는 게 P0 의 핵심.
    """
    german = load_uci_german_credit()
    credit_default = load_uci_credit_default()
    frames = [german, credit_default]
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