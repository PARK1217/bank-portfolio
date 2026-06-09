"use client";

import { useEffect } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { Protected } from "@/components/protected";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Spinner } from "@/components/ui/spinner";
import { useFetch } from "@/lib/use-fetch";
import { showApiError } from "@/lib/toast";


/** SCR-AC-003 통장 사본 — 계좌 개설 확인서(카카오뱅크식)를 렌더링하고 인쇄. */

interface PassbookPageResponse {
  account_token: string;
  holder_name: string | null;
  account_no: string | null;
  account_alias: string | null;
  account_type_cd: string | null;
  open_date: string | null;
  bank_name: string;
}


function depositKindLabel(cd: string | null): string {
  switch (cd) {
    case "SAVING": return "입출금통장";
    case "DEPOSIT": return "정기예금";
    case "INSTALL":
    case "INSTALLMENT": return "정기적금";
    case "FOREIGN": return "외화통장";
    case "LOAN": return "대출";
    default: return "예금통장";
  }
}

function fmtOpenDate(yyyymmdd: string | null): string {
  if (!yyyymmdd || yyyymmdd.length < 8) return "-";
  return `${yyyymmdd.slice(0, 4)}.${yyyymmdd.slice(4, 6)}.${yyyymmdd.slice(6, 8)}`;
}


/** 통장 사본 (계좌 개설 확인서). */
function PassbookCopy({
  bankName,
  accountNo,
  holderName,
  kind,
  openDate,
}: {
  bankName: string;
  accountNo: string;
  holderName: string;
  kind: string;
  openDate: string;
}) {
  const W = 600;
  const H = 440;
  return (
    <svg
      viewBox={`0 0 ${W} ${H}`}
      width="100%"
      role="img"
      aria-label="통장 사본"
      style={{ fontFamily: "'Pretendard', system-ui, sans-serif" }}
    >
      {/* 문서 배경 */}
      <rect x={0} y={0} width={W} height={H} fill="#ffffff" />
      <rect x={1} y={1} width={W - 2} height={H - 2} fill="none" stroke="#e5e7eb" strokeWidth={2} />

      {/* 상단: 로고 + 은행명 */}
      <rect x={44} y={44} width={46} height={46} rx={10} fill="#13315c" />
      <circle cx={67} cy={67} r={11} fill="#5b9bf3" />
      <circle cx={67} cy={67} r={4} fill="#fff" />
      <text x={W - 44} y={76} fontSize={26} fontWeight={800} fill="#13315c" textAnchor="end">{bankName}</text>

      {/* 예금주 */}
      <text x={44} y={170} fontSize={28} fontWeight={800} fill="#111827">
        {holderName}<tspan fontSize={20} fontWeight={500} fill="#374151"> 님</tspan>
      </text>

      {/* 정보 행 */}
      <text x={44} y={222} fontSize={15} fill="#9ca3af">예금종류</text>
      <text x={170} y={222} fontSize={16} fontWeight={600} fill="#111827">{kind}</text>
      <text x={44} y={256} fontSize={15} fill="#9ca3af">계좌번호</text>
      <text x={170} y={256} fontSize={16} fontWeight={700} fontFamily="ui-monospace, monospace" fill="#111827">{accountNo}</text>
      <text x={44} y={290} fontSize={15} fill="#9ca3af">개설일</text>
      <text x={170} y={290} fontSize={16} fontWeight={600} fill="#111827">{openDate}</text>

      {/* 구분선 */}
      <line x1={44} y1={322} x2={W - 44} y2={322} stroke="#e5e7eb" strokeWidth={1.5} />

      {/* 확인 문구 */}
      <text x={44} y={356} fontSize={15} fill="#374151">위와 같이 계좌가 개설되어 있음을 확인합니다.</text>

      {/* 하단: 은행(주) + 인감 */}
      <text x={W - 120} y={410} fontSize={16} fontWeight={700} fill="#111827" textAnchor="end">{bankName}(주)</text>
      <rect x={W - 104} y={388} width={48} height={48} rx={5} fill="none" stroke="#c0392b" strokeWidth={1.6} />
      <text x={W - 80} y={409} fontSize={11} fontWeight={700} fill="#c0392b" textAnchor="middle">다온</text>
      <text x={W - 80} y={424} fontSize={11} fontWeight={700} fill="#c0392b" textAnchor="middle">은행인</text>
    </svg>
  );
}


function PassbookContent({ token }: { token: string }) {
  const { data, error, loading } = useFetch<PassbookPageResponse>(
    `/api/accounts/${token}/passbook`,
  );

  useEffect(() => {
    if (error) showApiError(error, "통장 사본을 불러오지 못했습니다.");
  }, [error]);

  if (loading && !data) return <Spinner label="통장 사본 생성…" />;
  if (!data) return null;

  const bankName = data.bank_name;
  const accountNo = data.account_no ?? data.account_token.slice(0, 12).toUpperCase();
  const holderName = data.holder_name ?? "고객";
  const kind = depositKindLabel(data.account_type_cd);
  const openDate = fmtOpenDate(data.open_date);

  return (
    <div className="space-y-3">
      {/* 인쇄 시 통장 사본만 출력 */}
      <style>{`
        @media print {
          body * { visibility: hidden !important; }
          .passbook-print, .passbook-print * { visibility: visible !important; }
          .passbook-print { position: absolute; left: 0; top: 0; width: 100%; border: none !important; box-shadow: none !important; }
          .no-print { display: none !important; }
          @page { margin: 16mm; }
        }
      `}</style>

      <div className="no-print flex justify-end">
        <Button size="sm" onClick={() => window.print()}>
          🖨️ 인쇄하기
        </Button>
      </div>

      <Card className="passbook-print">
        <CardContent className="px-3 pb-4 pt-4">
          <div className="mx-auto max-w-[520px] overflow-hidden rounded-lg border bg-white shadow-md">
            <PassbookCopy
              bankName={bankName}
              accountNo={accountNo}
              holderName={holderName}
              kind={kind}
              openDate={openDate}
            />
          </div>
        </CardContent>
      </Card>
    </div>
  );
}


export default function Page() {
  const params = useParams<{ accountToken: string }>();
  return (
    <Protected>
      <main className="container max-w-3xl py-8 animate-fade-in">
        <div className="mb-4">
          <Link
            href={`/accounts/${params.accountToken}`}
            className="text-xs text-muted-foreground hover:text-foreground"
          >
            ← 계좌 상세
          </Link>
          <h1 className="mt-1 text-xl font-semibold">통장 사본</h1>
          <p className="text-xs text-muted-foreground">
            계좌 개설 확인서입니다. 인쇄하기를 누르면 통장 사본이 출력됩니다.
          </p>
        </div>
        <PassbookContent token={params.accountToken} />
      </main>
    </Protected>
  );
}
