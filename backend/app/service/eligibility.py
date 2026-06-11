"""상품 가입 자격(연령·대상) 검증.

PRODUCT.MIN_AGE/MAX_AGE/TARGET_CUSTOMER_CD 와 고객 PARTY 정보(생년·관계자유형·식별번호유형)를
대조해 자격 미달이면 가입을 막는다. 서버가 최종 차단(개설 서비스에서 assert_eligible 호출).

대상 코드(시드 기준): ALL / INDIV(개인) / CORP(법인·사업자) / MINOR / SENIOR / YOUTH / FOREIGN.
- 연령대(MINOR/SENIOR/YOUTH)는 MIN_AGE/MAX_AGE 로도 표현돼 있어 연령 검사로 처리된다.
- CORP/FOREIGN 만 사람 속성(법인 여부·외국인 여부)을 추가로 본다.

식별 코드는 시드값(PERSON/RRN)과 명세 코멘트(B00100/B00200…) 둘 다 허용한다.
자격을 판별할 데이터가 없으면(예: PARTY 미연결, 생년 없음) 해당 검사는 건너뛴다(차단하지 않음).
"""

from __future__ import annotations

from datetime import datetime

from ..errors import E_NOT_FOUND, E_VALIDATION
from ..exceptions import BusinessError, NotFoundError

# 상품 fetch 시 함께 SELECT 할 자격 컬럼 (개설 서비스에서 재사용).
PRODUCT_ELIGIBILITY_COLUMNS = '"MIN_AGE", "MAX_AGE", "TARGET_CUSTOMER_CD"'

# 관계자유형 — 개인 / 법인. 시드는 PERSON, 명세 코멘트는 B00100/B00101/B00106.
_CORP_PARTY_TYPES = {"B00101", "B00106", "CORP", "법인"}
# 식별번호유형 — 외국인. 시드는 RRN(내국인), 외국인은 B00201.
_FOREIGN_ID_TYPES = {"B00201", "FOREIGN", "외국인"}


def _calc_age(birth_yyyymmdd: str | None, today: datetime | None = None) -> int | None:
    if not birth_yyyymmdd:
        return None
    s = str(birth_yyyymmdd).strip()
    if len(s) < 8 or not s[:8].isdigit():
        return None
    y, m, d = int(s[:4]), int(s[4:6]), int(s[6:8])
    today = today or datetime.now()
    age = today.year - y - ((today.month, today.day) < (m, d))
    return age if 0 <= age < 150 else None


def evaluate_eligibility(
    target_customer_cd: str | None,
    min_age: int | None,
    max_age: int | None,
    party,
    today: datetime | None = None,
) -> tuple[bool, str | None]:
    """(eligible, reason). reason 은 사용자 안내 문구(부적격 시)."""
    party_type = (party["PARTY_TYPE_CD"] or "").upper() if party else ""
    id_type = (party["ID_NO_TYPE_CD"] or "").upper() if party else ""
    age = _calc_age(party["BIRTH_FOUND_DATE"] if party else None, today)

    # 1) 연령
    if age is not None:
        if min_age is not None and age < int(min_age):
            return False, f"만 {int(min_age)}세 이상 가입할 수 있는 상품입니다. (현재 만 {age}세)"
        if max_age is not None and age > int(max_age):
            return False, f"만 {int(max_age)}세 이하 가입할 수 있는 상품입니다. (현재 만 {age}세)"

    # 2) 대상 (법인/외국인/개인 전용)
    target = (target_customer_cd or "ALL").upper()
    if target == "CORP":
        if party_type and party_type not in _CORP_PARTY_TYPES:
            return False, "법인(사업자) 전용 상품입니다. 개인 고객은 가입할 수 없습니다."
    elif target == "FOREIGN":
        if id_type and id_type not in _FOREIGN_ID_TYPES:
            return False, "외국인 전용 상품입니다."
    elif target == "INDIV":
        if party_type and party_type in _CORP_PARTY_TYPES:
            return False, "개인 고객 전용 상품입니다. 법인은 가입할 수 없습니다."
    # ALL / MINOR / SENIOR / YOUTH → 연령 검사로 처리됨

    return True, None


async def fetch_party_for_customer(conn, customer_no: int):
    return await conn.fetchrow(
        'SELECT p."PARTY_TYPE_CD", p."ID_NO_TYPE_CD", p."BIRTH_FOUND_DATE" '
        'FROM public."CUSTOMER" c JOIN public."PARTY" p ON p."PARTY_ID" = c."PARTY_ID" '
        'WHERE c."CUSTOMER_NO" = $1 AND (p."DELETE_YN" IS NULL OR p."DELETE_YN" = \'N\')',
        customer_no,
    )


async def assert_eligible(conn, customer_no: int, product) -> None:
    """개설 서비스 공용 가드 — 자격 미달이면 BusinessError. product 는 자격 컬럼을 포함해야 함."""
    party = await fetch_party_for_customer(conn, customer_no)
    ok, reason = evaluate_eligibility(
        product["TARGET_CUSTOMER_CD"], product["MIN_AGE"], product["MAX_AGE"], party
    )
    if not ok:
        raise BusinessError(E_VALIDATION, reason or "가입 자격이 맞지 않습니다.")


async def get_eligibility(conn, customer_no: int, product_id: int) -> dict:
    """프론트 프리체크용 — 자격 여부 + 사유 + 대상/연령 메타."""
    prod = await conn.fetchrow(
        'SELECT "PRODUCT_NAME", "MIN_AGE", "MAX_AGE", "TARGET_CUSTOMER_CD" '
        'FROM public."PRODUCT" WHERE "PRODUCT_ID" = $1 AND "DELETE_YN" = \'N\'',
        product_id,
    )
    if prod is None:
        raise NotFoundError(E_NOT_FOUND, "상품을 찾을 수 없습니다.")
    party = await fetch_party_for_customer(conn, customer_no)
    ok, reason = evaluate_eligibility(
        prod["TARGET_CUSTOMER_CD"], prod["MIN_AGE"], prod["MAX_AGE"], party
    )
    return {
        "eligible": ok,
        "reason": reason,
        "target_customer_cd": prod["TARGET_CUSTOMER_CD"],
        "min_age": int(prod["MIN_AGE"]) if prod["MIN_AGE"] is not None else None,
        "max_age": int(prod["MAX_AGE"]) if prod["MAX_AGE"] is not None else None,
    }
