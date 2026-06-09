"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { Protected } from "@/components/protected";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Spinner } from "@/components/ui/spinner";
import { toast } from "sonner";
import { api } from "@/lib/api";
import { useFetch } from "@/lib/use-fetch";
import { showApiError } from "@/lib/toast";
import { accountTypeLabel } from "@/lib/labels";


/** SCR-TR-005 자동이체 등록. AUTO_TRANSFER 신규 + SCHEDULE_RULE jsonb (격주/N요일). */

interface AccountSummary {
  account_token: string;
  alias: string | null;
  account_type_cd: string;
  currency: string;
  balance: number;
  hidden: boolean;
  account_no: string;
  status_cd: string;
}
interface AccountListData {
  accounts: AccountSummary[];
  total_balance_krw: number;
}

interface AutoTransferResponse {
  auto_token: string;
  next_execute_at: string | null;
}

const BANKS: { code: string; name: string }[] = [
  { code: "098", name: "다온뱅크" },
  { code: "004", name: "KB국민" },
  { code: "088", name: "신한" },
  { code: "081", name: "하나" },
  { code: "011", name: "농협" },
  { code: "003", name: "IBK기업" },
  { code: "090", name: "카카오뱅크" },
  { code: "089", name: "케이뱅크" },
  { code: "092", name: "토스뱅크" },
];

const DAYS_OF_WEEK = [
  { code: "MON", label: "월" },
  { code: "TUE", label: "화" },
  { code: "WED", label: "수" },
  { code: "THU", label: "목" },
  { code: "FRI", label: "금" },
  { code: "SAT", label: "토" },
  { code: "SUN", label: "일" },
];

const krw = new Intl.NumberFormat("ko-KR");
const fmt = (n: number) => `${krw.format(n)}원`;


interface FavoriteItem {
  id: number;
  alias: string;
  bank_cd: string;
  account_no: string;
  masked_account_no: string;
  account_holder_name: string;
}

// 자동이체 입금 대상으로 받을 수 있는 내 계좌 타입.
// DEPOSIT(정기예금)·LOAN(대출)은 추가 입금 불가 → 제외.
const INCOMING_TYPES = new Set(["SAVING", "INSTALL", "FOREIGN"]);

function NewAutoTransferForm() {
  const router = useRouter();
  const { data: accountsData, loading: accountsLoading } = useFetch<AccountListData>("/api/accounts");
  const accounts = useMemo(
    () => (accountsData?.accounts ?? []).filter((a) => !a.hidden && a.currency === "KRW"),
    [accountsData],
  );
  // 출금 가능한 계좌만 — 입출금식(SAVING, 마이너스통장 포함). 예금·적금·대출 제외.
  const withdrawAccounts = useMemo(
    () =>
      accounts.filter(
        (a) => !["DEPOSIT", "INSTALL", "INSTALLMENT", "LOAN"].includes(a.account_type_cd),
      ),
    [accounts],
  );
  const { data: favorites } = useFetch<FavoriteItem[]>("/api/transfer/favorites");

  const [fromToken, setFromToken] = useState("");
  const [toBank, setToBank] = useState("098");
  const [toAccount, setToAccount] = useState("");
  const [toHolder, setToHolder] = useState("");
  const [amount, setAmount] = useState("");
  // 입금 계좌 verify — 즉시이체와 동일한 흐름. ok 외엔 등록 차단.
  type VerifyStatus = "idle" | "loading" | "ok" | "not_found" | "error";
  const [verifyStatus, setVerifyStatus] = useState<VerifyStatus>("idle");
  const [verifyMessage, setVerifyMessage] = useState("");
  const [verifiedAccountNo, setVerifiedAccountNo] = useState("");
  const verifySeqRef = useRef(0);
  const [cycle, setCycle] = useState<"DAILY" | "WEEKLY" | "MONTHLY">("MONTHLY");
  const [monthlyDay, setMonthlyDay] = useState("25");
  const [dayOfWeek, setDayOfWeek] = useState("MON");
  const [startDate, setStartDate] = useState("");
  const [endDate, setEndDate] = useState("");
  const [withdrawMemo, setWithdrawMemo] = useState("");
  const [depositMemo, setDepositMemo] = useState("");
  const [linkedTo, setLinkedTo] = useState<"USER" | "INSTALLMENT" | "LOAN" | "UTILITY">("USER");
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (withdrawAccounts.length && !fromToken) setFromToken(withdrawAccounts[0].account_token);
  }, [withdrawAccounts, fromToken]);

  // 시작일 기본 = 오늘
  useEffect(() => {
    if (!startDate) setStartDate(new Date().toISOString().slice(0, 10));
  }, [startDate]);

  // 입금 계좌 verify (디바운스 600ms). 응답 정규형 account_no 를 등록 body 로 사용.
  useEffect(() => {
    setToHolder("");
    setVerifyMessage("");
    setVerifiedAccountNo("");
    if (toAccount.length < 6) {
      setVerifyStatus("idle");
      return;
    }
    setVerifyStatus("loading");
    const seq = ++verifySeqRef.current;
    const timer = setTimeout(async () => {
      try {
        const res = await api.post<{
          exists: boolean;
          holder_name: string | null;
          account_no: string;
          error: string | null;
        }>("/api/transfer/verify-account", {
          to_bank_cd: toBank,
          to_account_no: toAccount,
        });
        if (seq !== verifySeqRef.current) return;
        if (res.exists) {
          setToHolder(res.holder_name ?? "");
          setVerifyStatus("ok");
          setVerifyMessage(res.holder_name ?? "확인됨");
          setVerifiedAccountNo(res.account_no);
        } else if (res.error === "VERIFY_TIMEOUT" || res.error === "VERIFY_BROKER_DOWN") {
          setVerifyStatus("error");
          setVerifyMessage("타행 응답이 늦어 확인하지 못했습니다. 잠시 후 다시 시도해 주세요.");
        } else {
          setVerifyStatus("not_found");
          setVerifyMessage("실존하지 않는 계좌입니다. 은행과 계좌번호를 다시 확인해 주세요.");
        }
      } catch {
        if (seq !== verifySeqRef.current) return;
        setVerifyStatus("error");
        setVerifyMessage("계좌 확인 중 오류가 발생했습니다.");
      }
    }, 600);
    return () => clearTimeout(timer);
  }, [toBank, toAccount]);

  const verifyBlocks = verifyStatus !== "ok";

  // 빠른 선택 — "MY:account_no" 또는 "FAV:id" 형식 value 로 인코딩.
  // 선택 시 입금 은행·계좌·예금주 자동 채움 → useEffect 가 verify 자동 트리거.
  const fromAccount = accounts.find((a) => a.account_token === fromToken) ?? null;
  const incomingMyAccounts = accounts.filter(
    (a) =>
      INCOMING_TYPES.has(a.account_type_cd) &&
      a.account_no !== fromAccount?.account_no, // 출금=입금 같은 계좌 막기
  );
  function onQuickPick(v: string) {
    if (!v) return;
    if (v.startsWith("MY:")) {
      const no = v.slice(3);
      const a = accounts.find((x) => x.account_no === no);
      if (!a) return;
      setToBank("098");
      setToAccount(a.account_no);
      // toHolder 는 verify 응답으로 채워지므로 set 안 함
    } else if (v.startsWith("FAV:")) {
      const id = Number(v.slice(4));
      const f = (favorites ?? []).find((x) => x.id === id);
      if (!f) return;
      setToBank(f.bank_cd);
      setToAccount(f.account_no);
    }
  }

  const amountN = parseInt(amount.replace(/[^0-9]/g, ""), 10) || 0;

  async function onSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (submitting || !fromToken || !toAccount || amountN <= 0 || verifyBlocks) return;

    let monthly_exec_day: number | null = null;
    let schedule_rule: Record<string, unknown> | null = null;
    if (cycle === "MONTHLY") monthly_exec_day = parseInt(monthlyDay, 10);
    if (cycle === "WEEKLY") schedule_rule = { day_of_week: dayOfWeek };

    setSubmitting(true);
    try {
      await api.post<AutoTransferResponse>(
        "/api/transfer/auto",
        {
          from_account_token: fromToken,
          to_bank_cd: toBank,
          to_account_no: verifiedAccountNo || toAccount,
          to_holder_name: toHolder || null,
          amount_krw: amountN,
          cycle_type_cd: cycle,
          monthly_exec_day,
          schedule_rule,
          valid_start_date: startDate,
          valid_end_date: endDate || null,
          withdraw_memo: withdrawMemo || null,
          deposit_memo: depositMemo || null,
          linked_to: linkedTo,
          linked_id: null,
        },
        { idempotent: true },
      );
      toast.success("자동이체가 등록되었습니다.");
      router.push("/transfer/auto");
    } catch (err) {
      showApiError(err, "자동이체 등록에 실패했습니다.");
    } finally {
      setSubmitting(false);
    }
  }

  if (accountsLoading && !accountsData) return <Spinner label="계좌 불러오는 중…" />;
  if (!accounts.length) {
    return (
      <Card>
        <CardHeader>
          <CardTitle>이체 가능한 계좌가 없습니다</CardTitle>
        </CardHeader>
      </Card>
    );
  }

  return (
    <Card>
      <CardHeader>        <CardTitle className="mt-1">자동이체 등록</CardTitle>
        <CardDescription>주기와 시작일을 지정하면 다음 실행 일정이 자동 계산됩니다.</CardDescription>
      </CardHeader>
      <CardContent>
        <form onSubmit={onSubmit} className="space-y-4">
          <Field label="출금 계좌" required>
            <select
              className="h-10 w-full rounded-md border border-input bg-background px-3 text-sm"
              value={fromToken}
              onChange={(e) => setFromToken(e.target.value)}
              required
            >
              {withdrawAccounts.map((a) => (
                <option key={a.account_token} value={a.account_token}>
                  {(a.alias ?? accountTypeLabel(a.account_type_cd)) + " · " + a.account_no + " · " + fmt(a.balance)}
                </option>
              ))}
            </select>
          </Field>

          {incomingMyAccounts.length || (favorites && favorites.length) ? (
            <Field label="빠른 선택">
              <select
                className="h-10 w-full rounded-md border border-input bg-background px-3 text-sm"
                value=""
                onChange={(e) => onQuickPick(e.target.value)}
              >
                <option value="">직접 입력</option>
                {incomingMyAccounts.length ? (
                  <optgroup label="내 계좌 (자유입출금 / 적금 / 외화)">
                    {incomingMyAccounts.map((a) => (
                      <option key={`MY-${a.account_no}`} value={`MY:${a.account_no}`}>
                        {(a.alias ?? accountTypeLabel(a.account_type_cd)) + " · " + a.account_no}
                      </option>
                    ))}
                  </optgroup>
                ) : null}
                {favorites && favorites.length ? (
                  <optgroup label="자주 쓰는 계좌">
                    {favorites.map((f) => (
                      <option key={`FAV-${f.id}`} value={`FAV:${f.id}`}>
                        {`${f.alias} · ${f.masked_account_no} · ${f.account_holder_name}`}
                      </option>
                    ))}
                  </optgroup>
                ) : null}
              </select>
            </Field>
          ) : null}

          <div className="grid grid-cols-[140px_1fr] gap-2">
            <Field label="입금 은행" required>
              <select
                className="h-10 w-full rounded-md border border-input bg-background px-3 text-sm"
                value={toBank}
                onChange={(e) => setToBank(e.target.value)}
              >
                {BANKS.map((b) => (
                  <option key={b.code} value={b.code}>
                    {b.name}
                  </option>
                ))}
              </select>
            </Field>
            <Field label="입금 계좌번호" required>
              <Input
                inputMode="numeric"
                placeholder="숫자만 입력 (- 자동 제거)"
                value={toAccount}
                onChange={(e) => setToAccount(e.target.value.replace(/[^0-9]/g, ""))}
                required
              />
            </Field>
          </div>

          <Field label="예금주">
            <Input
              placeholder={
                verifyStatus === "loading"
                  ? "예금주 확인 중…"
                  : "은행과 계좌번호를 입력하면 자동으로 표시됩니다"
              }
              maxLength={20}
              value={toHolder}
              onChange={(e) => setToHolder(e.target.value)}
              readOnly
            />
            {verifyMessage ? (
              <p
                className={`mt-1 text-xs ${
                  verifyStatus === "ok"
                    ? "text-success"
                    : verifyStatus === "not_found"
                    ? "text-destructive"
                    : verifyStatus === "error"
                    ? "text-warning"
                    : "text-muted-foreground"
                }`}
              >
                {verifyStatus === "ok" ? "확인됨 · 예금주 " : ""}
                {verifyMessage}
              </p>
            ) : null}
          </Field>

          <Field label="이체 금액 (원)" required>
            <Input
              inputMode="numeric"
              value={amount ? krw.format(amountN) : ""}
              onChange={(e) => setAmount(e.target.value)}
              required
            />
          </Field>

          <Field label="주기" required>
            <div className="flex gap-2">
              {(["DAILY", "WEEKLY", "MONTHLY"] as const).map((c) => (
                <button
                  key={c}
                  type="button"
                  onClick={() => setCycle(c)}
                  className={`flex-1 rounded-md border py-2 text-sm ${
                    cycle === c
                      ? "border-primary bg-primary text-primary-foreground"
                      : "border-input bg-background hover:bg-accent"
                  }`}
                >
                  {c === "DAILY" ? "매일" : c === "WEEKLY" ? "매주" : "매월"}
                </button>
              ))}
            </div>
          </Field>

          {cycle === "WEEKLY" ? (
            <Field label="요일" required>
              <div className="flex flex-wrap gap-1">
                {DAYS_OF_WEEK.map((d) => (
                  <button
                    key={d.code}
                    type="button"
                    onClick={() => setDayOfWeek(d.code)}
                    className={`h-9 w-9 rounded-md border text-sm ${
                      dayOfWeek === d.code
                        ? "border-primary bg-primary text-primary-foreground"
                        : "border-input bg-background hover:bg-accent"
                    }`}
                  >
                    {d.label}
                  </button>
                ))}
              </div>
            </Field>
          ) : null}

          {cycle === "MONTHLY" ? (
            <Field label="매월 실행일 (1~31)" required>
              <Input
                type="number"
                min={1}
                max={31}
                value={monthlyDay}
                onChange={(e) => setMonthlyDay(e.target.value)}
                required
              />
            </Field>
          ) : null}

          <div className="grid grid-cols-2 gap-2">
            <Field label="시작일" required>
              <Input
                type="date"
                value={startDate}
                onChange={(e) => setStartDate(e.target.value)}
                required
              />
            </Field>
            <Field label="종료일 (선택)">
              <Input type="date" value={endDate} onChange={(e) => setEndDate(e.target.value)} />
            </Field>
          </div>

          <Field label="용도 분류">
            <select
              className="h-10 w-full rounded-md border border-input bg-background px-3 text-sm"
              value={linkedTo}
              onChange={(e) => setLinkedTo(e.target.value as typeof linkedTo)}
            >
              <option value="USER">일반 이체</option>
              <option value="UTILITY">공과금</option>
              <option value="INSTALLMENT">적금 납입</option>
              <option value="LOAN">대출 상환</option>
            </select>
          </Field>

          <Field label="내 통장 메모 (선택)">
            <Input
              maxLength={100}
              placeholder="내 통장 거래내역에 표시"
              value={withdrawMemo}
              onChange={(e) => setWithdrawMemo(e.target.value)}
            />
          </Field>

          <Field label="받는 분 통장 메모 (선택)">
            <Input
              maxLength={100}
              placeholder="상대방 통장에 표시"
              value={depositMemo}
              onChange={(e) => setDepositMemo(e.target.value)}
            />
          </Field>

          <Button
            type="submit"
            className="w-full"
            disabled={submitting || verifyBlocks || amountN <= 0}
          >
            {submitting
              ? "등록 중…"
              : verifyStatus === "loading"
              ? "예금주 확인 중…"
              : "자동이체 등록"}
          </Button>
        </form>
      </CardContent>
    </Card>
  );
}

function Field({
  label,
  required,
  children,
}: {
  label: string;
  required?: boolean;
  children: React.ReactNode;
}) {
  return (
    <label className="block space-y-1.5">
      <span className="text-xs font-medium text-muted-foreground">
        {label}
        {required ? <span className="text-destructive"> *</span> : null}
      </span>
      {children}
    </label>
  );
}

export default function Page() {
  return (
    <Protected>
      <main className="container max-w-md py-8 animate-fade-in">
        <NewAutoTransferForm />
      </main>
    </Protected>
  );
}