"use client";

// AI 비용 — /api/admin/agent-runs/costs
// 저장은 달러(AI_AGENT_STEP.COST_USD = 토큰 × config/llm_prices.yaml 단가), 원화는 한국은행 ECOS 환율(기준일 표시)로 계산.
// 합계는 실행 기록(LLM 단계) 합과 같다. 공개 데모 하루 상한(AI_DAILY_BUDGET_USD) 대비 오늘 사용액도 보여 준다.

import { useCallback, useEffect, useState } from "react";
import { CircleDollarSign, RefreshCw } from "lucide-react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Spinner } from "@/components/ui/spinner";
import { Table, TBody, TD, TH, THead, TR } from "@/components/ui/table";
import { api, type AgentCostsResponse, type CostBucket, type CostPeriod } from "@/lib/api";
import { fmtNumber } from "@/lib/utils";
import { PRICE_UNKNOWN, fmtKrw, fmtRateDate, fmtUsd } from "@/lib/money";

const USER_TYPE_LABEL: Record<string, string> = {
  admin: "관리자",
  member: "일반 고객",
  demo: "데모 계정",
  system: "백그라운드(평가·설명)",
  unknown: "구분 없음(이전 기록)",
};

const AGENT_LABEL: Record<string, string> = {
  faq_agent: "약관·FAQ 상담",
  router: "안내(분류)",
  fds_explain_agent: "이상거래 설명",
  faq_draft_agent: "FAQ 초안",
  answer_eval_agent: "답변 평가",
  query_rewrite: "질문 다시 쓰기",
};

type GroupKey = "by_model" | "by_agent" | "by_user_type";
const GROUPS: { key: GroupKey; label: string }[] = [
  { key: "by_model", label: "모델별" },
  { key: "by_agent", label: "기능별" },
  { key: "by_user_type", label: "사용자 구분별" },
];

function bucketName(group: GroupKey, key: string | null): string {
  if (!key) return "-";
  if (group === "by_user_type") return USER_TYPE_LABEL[key] ?? key;
  if (group === "by_agent") return AGENT_LABEL[key] ? `${AGENT_LABEL[key]} (${key})` : key;
  return key.replace(":", " · ");
}

export function AiCostsSection() {
  const [data, setData] = useState<AgentCostsResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [period, setPeriod] = useState<"today" | "month">("today");
  const [group, setGroup] = useState<GroupKey>("by_model");

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setData(await api.get<AgentCostsResponse>("/api/admin/agent-runs/costs"));
    } catch (err) {
      setError(err instanceof Error ? err.message : "비용을 불러오지 못했습니다.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const rate = data?.fx?.rate ?? null;
  const p: CostPeriod | undefined = data?.periods?.[period];

  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="text-base flex items-center justify-between">
          <span className="flex items-center gap-2">
            <CircleDollarSign className="h-4 w-4 text-primary" />
            AI 비용
          </span>
          <Button variant="outline" size="sm" onClick={() => void load()} disabled={loading}>
            <RefreshCw className={`mr-1 h-3 w-3 ${loading ? "animate-spin" : ""}`} />
            새로고침
          </Button>
        </CardTitle>
        <CardDescription className="text-xs">
          토큰 × 단가표로 계산한 달러를 저장하고, 원화는 한국은행 ECOS 원/달러 매매기준율로 바꿔 보여 줍니다.
          {data?.fx ? (
            <span className="ml-1">
              환율 {data.fx.rate.toLocaleString("ko-KR")}원
              {data.fx.date ? ` (기준일 ${fmtRateDate(data.fx.date)})` : ""} · {data.fx.source}
            </span>
          ) : (
            <span className="ml-1">환율을 아직 받지 못해 달러로만 표시합니다.</span>
          )}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {error && <div className="rounded-md bg-destructive/10 p-3 text-xs text-destructive">{error}</div>}
        {!data && loading && <Spinner />}
        {data && !data.trace_enabled && (
          <div className="text-xs text-muted-foreground">실행 기록이 꺼져 있습니다(db/30_agent_trace.sql 적용 필요).</div>
        )}
        {data && data.trace_enabled && !data.usd_enabled && (
          <div className="text-xs text-muted-foreground">달러 비용 칸이 없습니다(db/31_ai_settings.sql 적용 필요).</div>
        )}

        {data && <BudgetBar data={data} rate={rate} />}

        {data?.usd_enabled && (
          <>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              {(["today", "month"] as const).map((k) => {
                const pp = data.periods[k];
                return (
                  <button
                    key={k}
                    type="button"
                    onClick={() => setPeriod(k)}
                    className={`rounded-md border p-3 text-left ${period === k ? "border-primary bg-primary/5" : ""}`}
                  >
                    <div className="text-[11px] text-muted-foreground">{k === "today" ? "오늘" : "이번 달"}</div>
                    <div className="mt-1 text-xl font-semibold tabular-nums">{fmtUsd(pp?.cost_usd ?? 0)}</div>
                    <div className="text-xs text-muted-foreground tabular-nums">
                      {fmtKrw(pp?.cost_usd ?? 0, rate) ?? "원화 환율 없음"} · 호출 {fmtNumber(pp?.calls ?? 0)}건 · 토큰{" "}
                      {fmtNumber((pp?.input_tokens ?? 0) + (pp?.output_tokens ?? 0))}
                    </div>
                    {pp && pp.cost_unknown_calls > 0 && (
                      <div className="mt-1 text-[11px] text-warning">
                        {PRICE_UNKNOWN} {fmtNumber(pp.cost_unknown_calls)}건은 합계에 빠져 있음
                      </div>
                    )}
                  </button>
                );
              })}
            </div>

            <div className="flex flex-wrap items-center gap-1 text-xs">
              {GROUPS.map((g) => (
                <Button key={g.key} size="sm" variant={group === g.key ? "default" : "outline"} onClick={() => setGroup(g.key)}>
                  {g.label}
                </Button>
              ))}
              <span className="ml-2 text-muted-foreground">{period === "today" ? "오늘" : "이번 달"} 기준</span>
            </div>
            <BucketTable rows={p?.[group] ?? []} group={group} rate={rate} />
          </>
        )}
      </CardContent>
    </Card>
  );
}

function BudgetBar({ data, rate }: { data: AgentCostsResponse; rate: number | null }) {
  const b = data.budget;
  if (b.limit_usd === null) {
    return <div className="text-xs text-muted-foreground">하루 비용 상한 없음(AI_DAILY_BUDGET_USD 미설정). 오늘 {fmtUsd(b.spent_usd)}</div>;
  }
  const pct = Math.min(100, b.limit_usd > 0 ? (b.spent_usd / b.limit_usd) * 100 : 100);
  return (
    <div className="space-y-1">
      <div className="flex items-center justify-between text-xs">
        <span>
          하루 상한 대비 <span className="font-medium tabular-nums">{fmtUsd(b.spent_usd)}</span> / {fmtUsd(b.limit_usd)}
          {rate ? <span className="ml-1 text-muted-foreground">({fmtKrw(b.spent_usd, rate)} / {fmtKrw(b.limit_usd, rate)})</span> : null}
        </span>
        {b.reached ? <Badge variant="destructive">상한 도달 — 새 AI 호출 멈춤</Badge> : <Badge variant="muted">{pct.toFixed(0)}%</Badge>}
      </div>
      <div className="h-2 w-full overflow-hidden rounded bg-muted">
        <div className={`h-full ${b.reached ? "bg-destructive" : pct >= 80 ? "bg-warning" : "bg-primary"}`} style={{ width: `${pct}%` }} />
      </div>
      <div className="text-[11px] text-muted-foreground">
        고객·관리자 챗봇과 백그라운드(답변 평가·이상거래 설명) 호출을 하나의 상한으로 묶습니다. 상한에 닿으면 그날은 LLM 없이 안내 문구로 답합니다.
      </div>
    </div>
  );
}

function BucketTable({ rows, group, rate }: { rows: CostBucket[]; group: GroupKey; rate: number | null }) {
  if (rows.length === 0) return <div className="text-xs text-muted-foreground">이 기간에 LLM 호출이 없습니다.</div>;
  return (
    <Table>
      <THead>
        <TR>
          <TH>{GROUPS.find((g) => g.key === group)?.label.replace("별", "")}</TH>
          <TH className="text-right">호출</TH>
          <TH className="text-right">입력/출력 토큰</TH>
          <TH className="text-right">달러</TH>
          <TH className="text-right">원화</TH>
        </TR>
      </THead>
      <TBody>
        {rows.map((r) => (
          <TR key={r.key ?? "-"}>
            <TD className="text-xs">{bucketName(group, r.key)}</TD>
            <TD className="text-right text-xs tabular-nums">{fmtNumber(r.calls)}</TD>
            <TD className="text-right text-xs tabular-nums">
              {fmtNumber(r.input_tokens)} / {fmtNumber(r.output_tokens)}
            </TD>
            <TD className="text-right text-xs tabular-nums">
              {r.cost_unknown_calls > 0 && !r.cost_usd ? PRICE_UNKNOWN : fmtUsd(r.cost_usd)}
              {r.cost_unknown_calls > 0 && r.cost_usd ? <span className="ml-1 text-warning">(+{PRICE_UNKNOWN} {r.cost_unknown_calls}건)</span> : null}
            </TD>
            <TD className="text-right text-xs tabular-nums">{fmtKrw(r.cost_usd, rate) ?? "-"}</TD>
          </TR>
        ))}
      </TBody>
    </Table>
  );
}
