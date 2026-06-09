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


/** SCR-AC-003 통장 표지(앞면) — 실물 통장 첫 면을 SVG로 렌더링하고 인쇄. */

interface PassbookPageResponse {
  account_token: string;
  holder_name: string | null;
  account_no: string | null;
  account_alias: string | null;
  account_type_cd: string | null;
  bank_name: string;
}


function acctTypeLabel(cd: string | null): string {
  switch (cd) {
    case "SAVING": return "자유입출금예금";
    case "DEPOSIT": return "정기예금";
    case "INSTALL":
    case "INSTALLMENT": return "정기적금";
    case "FOREIGN": return "외화예금";
    case "LOAN": return "대출";
    default: return "예금";
  }
}


/** 실물 통장 표지(앞면). */
function PassbookCover({
  bankName,
  accountNo,
  holderName,
  typeLabel,
  alias,
}: {
  bankName: string;
  accountNo: string;
  holderName: string;
  typeLabel: string;
  alias: string | null;
}) {
  const W = 600;
  const H = 380;
  return (
    <svg
      viewBox={`0 0 ${W} ${H}`}
      width="100%"
      role="img"
      aria-label="통장 표지"
      style={{ fontFamily: "'Pretendard', system-ui, sans-serif" }}
    >
      <defs>
        <linearGradient id="cover" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stopColor="#13315c" />
          <stop offset="1" stopColor="#0b1f3f" />
        </linearGradient>
        <pattern id="guilloche" width="40" height="40" patternUnits="userSpaceOnUse" patternTransform="rotate(15)">
          <circle cx="20" cy="20" r="16" fill="none" stroke="#ffffff" strokeOpacity="0.05" strokeWidth="1" />
        </pattern>
      </defs>

      {/* 커버 */}
      <rect x={0} y={0} width={W} height={H} rx={14} fill="url(#cover)" />
      <rect x={0} y={0} width={W} height={H} rx={14} fill="url(#guilloche)" />
      <rect x={14} y={14} width={W - 28} height={H - 28} rx={8} fill="none" stroke="#d4b06a" strokeWidth={1.5} strokeOpacity={0.8} />

      {/* 은행 로고 + 이름 */}
      <circle cx={46} cy={50} r={12} fill="#4f8ef7" />
      <circle cx={46} cy={50} r={5} fill="#fff" />
      <text x={68} y={57} fontSize={20} fontWeight={800} fill="#fff">{bankName}</text>
      <text x={W - 30} y={50} fontSize={11} textAnchor="end" fill="#9bb4d8" letterSpacing={2}>DAON BANK</text>

      {/* 큰 제목 */}
      <text x={W / 2} y={172} fontSize={62} fontWeight={800} fill="#f5e7c4" textAnchor="middle" letterSpacing={24}>통장</text>
      <text x={W / 2} y={202} fontSize={14} fill="#cdd9ee" textAnchor="middle" letterSpacing={6}>{typeLabel}</text>

      {/* 정보 밴드 */}
      <rect x={40} y={238} width={W - 80} height={106} rx={8} fill="#fbf7ec" />
      <text x={64} y={272} fontSize={11} fill="#8a7a55">예금주</text>
      <text x={150} y={272} fontSize={14} fontWeight={600} fill="#1f2937">{holderName}</text>
      <text x={64} y={302} fontSize={11} fill="#8a7a55">계좌번호</text>
      <text x={150} y={302} fontSize={15} fontWeight={600} fontFamily="ui-monospace, monospace" fill="#1f2937">{accountNo}</text>
      <text x={64} y={330} fontSize={11} fill="#8a7a55">상품</text>
      <text x={150} y={330} fontSize={13} fill="#1f2937">{alias ?? typeLabel}</text>

      {/* 날인 칸 */}
      <rect x={W - 116} y={258} width={64} height={64} rx={4} fill="none" stroke="#c0392b" strokeWidth={1.5} />
      <text x={W - 84} y={298} fontSize={22} fill="#c0392b" textAnchor="middle">인</text>
    </svg>
  );
}


function PassbookContent({ token }: { token: string }) {
  const { data, error, loading } = useFetch<PassbookPageResponse>(
    `/api/accounts/${token}/passbook`,
  );

  useEffect(() => {
    if (error) showApiError(error, "통장 표지를 불러오지 못했습니다.");
  }, [error]);

  if (loading && !data) return <Spinner label="통장 표지 렌더링…" />;
  if (!data) return null;

  const bankName = data.bank_name;
  const accountNo = data.account_no ?? data.account_token.slice(0, 12).toUpperCase();
  const holderName = data.holder_name ?? "고객";
  const typeLabel = acctTypeLabel(data.account_type_cd);

  return (
    <div className="space-y-3">
      {/* 인쇄 시 표지만 출력 */}
      <style>{`
        @media print {
          body * { visibility: hidden !important; }
          .passbook-print, .passbook-print * { visibility: visible !important; }
          .passbook-print { position: absolute; left: 0; top: 0; width: 100%; border: none !important; }
          .no-print { display: none !important; }
          @page { margin: 12mm; }
        }
      `}</style>

      <div className="no-print flex justify-end">
        <Button size="sm" onClick={() => window.print()}>
          🖨️ 인쇄하기
        </Button>
      </div>

      <Card className="passbook-print">
        <CardContent className="px-3 pb-3 pt-3">
          <div className="overflow-hidden rounded-md border">
            <PassbookCover
              bankName={bankName}
              accountNo={accountNo}
              holderName={holderName}
              typeLabel={typeLabel}
              alias={data.account_alias}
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
          <h1 className="mt-1 text-xl font-semibold">통장 표지</h1>
          <p className="text-xs text-muted-foreground">
            실물 통장 앞면입니다. 인쇄하기를 누르면 표지가 출력됩니다.
          </p>
        </div>
        <PassbookContent token={params.accountToken} />
      </main>
    </Protected>
  );
}
