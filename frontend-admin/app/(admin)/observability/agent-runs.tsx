"use client";

// 에이전트 실행 흐름 — AI_AGENT_RUN / AI_AGENT_STEP (/api/admin/agent-runs)
// 1) 요청 목록  2) 실행 흐름(지나간 노드 강조 그래프)  3) 단계별 펼치기  4) 에이전트별·모델별 토큰·비용
// 권한은 감사 로그와 같다(require_admin) — 다른 사용자의 질문 요약이 보이기 때문.

import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import { ChevronDown, ChevronRight, GitBranch, RefreshCw } from "lucide-react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Spinner } from "@/components/ui/spinner";
import { Table, TBody, TD, TH, THead, TR } from "@/components/ui/table";
import {
  api,
  type AgentGraphResponse,
  type AgentRun,
  type AgentRunDetail,
  type AgentRunListResponse,
  type AgentStep,
  type AgentUsageResponse,
} from "@/lib/api";
import { fmtDateTime, fmtNumber } from "@/lib/utils";
import { PRICE_UNKNOWN, fmtUsd } from "@/lib/money";

const STATUS_VARIANT: Record<string, "success" | "warning" | "destructive" | "muted" | "primary"> = {
  ok: "success",
  handoff: "warning",
  refused: "muted",
  error: "destructive",
  running: "primary",
};

const ENTRY_LABEL: Record<string, string> = {
  chat: "챗봇",
  fds: "이상거래 설명",
  admin: "FAQ 초안",
  eval: "답변 평가",
};

const KIND_STYLE: Record<string, string> = {
  guard: "bg-muted text-muted-foreground",
  router: "bg-primary/15 text-primary",
  agent: "bg-success/15 text-success",
  tool: "bg-secondary text-secondary-foreground",
  llm: "bg-warning/15 text-warning",
  finalize: "bg-muted text-muted-foreground",
};

// 비용은 달러로 저장·표시(원화 합계는 「AI 비용」 카드에서 ECOS 환율로)
function fmtCost(v: number | null | undefined, hasTokens: boolean): string {
  if (!hasTokens) return "-";
  return fmtUsd(v);
}


export function AgentRunsSection() {
  const [list, setList] = useState<AgentRunListResponse | null>(null);
  const [entry, setEntry] = useState("");
  const [status, setStatus] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [openRun, setOpenRun] = useState<string | null>(null);
  const [usageDays, setUsageDays] = useState(7);
  const [usage, setUsage] = useState<AgentUsageResponse | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const p = new URLSearchParams({ days: "30", limit: "50" });
      if (entry) p.set("entry", entry);
      if (status) p.set("status", status);
      setList(await api.get<AgentRunListResponse>(`/api/admin/agent-runs?${p.toString()}`));
    } catch (err) {
      setError(err instanceof Error ? err.message : "실행 기록을 불러오지 못했습니다.");
    } finally {
      setLoading(false);
    }
  }, [entry, status]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    (async () => {
      try {
        setUsage(await api.get<AgentUsageResponse>(`/api/admin/agent-runs/usage?days=${usageDays}`));
      } catch {
        setUsage(null);
      }
    })();
  }, [usageDays]);

  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="text-base flex items-center justify-between">
          <span className="flex items-center gap-2">
            <GitBranch className="h-4 w-4 text-primary" />
            에이전트 실행 흐름
          </span>
          <Button variant="outline" size="sm" onClick={() => void load()} disabled={loading}>
            <RefreshCw className={`mr-1 h-3 w-3 ${loading ? "animate-spin" : ""}`} />
            새로고침
          </Button>
        </CardTitle>
        <CardDescription className="text-xs">
          AI_AGENT_RUN · AI_AGENT_STEP — 안내 에이전트 → 기능 에이전트 → 도구 · LLM 순서, 단계별 입력·출력(가린 요약), 토큰, 비용.
          비용은 토큰 × 단가표(config/llm_prices.yaml)로 계산한 달러이고, 단가표에 없는 모델은 &quot;{PRICE_UNKNOWN}&quot;으로 표시합니다.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <UsagePanel usage={usage} days={usageDays} onDays={setUsageDays} />

        <div className="flex flex-wrap items-center gap-2 text-xs">
          <select className="h-8 rounded-md border bg-background px-2" value={entry} onChange={(e) => setEntry(e.target.value)}>
            <option value="">진입 전체</option>
            <option value="chat">챗봇</option>
            <option value="fds">이상거래 설명</option>
            <option value="admin">FAQ 초안</option>
            <option value="eval">답변 평가</option>
          </select>
          <select className="h-8 rounded-md border bg-background px-2" value={status} onChange={(e) => setStatus(e.target.value)}>
            <option value="">상태 전체</option>
            <option value="ok">ok</option>
            <option value="handoff">handoff</option>
            <option value="refused">refused</option>
            <option value="error">error</option>
          </select>
          {list ? <span className="text-muted-foreground">최근 30일 {fmtNumber(list.total)}건</span> : null}
        </div>

        {error ? <p className="text-sm text-destructive">{error}</p> : null}
        {list && !list.trace_enabled ? (
          <p className="rounded-md border border-dashed bg-muted/30 p-4 text-center text-sm text-muted-foreground">
            실행 기록이 꺼져 있습니다. db/30_agent_trace.sql 을 적용하고 AGENT_TRACE_ENABLED=1 인지 확인하세요.
          </p>
        ) : null}

        {loading && !list ? (
          <div className="flex justify-center p-6"><Spinner /></div>
        ) : list && list.items.length > 0 ? (
          <Table>
            <THead>
              <TR>
                <TH className="w-6" />
                <TH>시각</TH>
                <TH>진입</TH>
                <TH>요청 요약</TH>
                <TH>경로</TH>
                <TH>상태 / 결과</TH>
                <TH className="text-right">토큰 (입력/출력)</TH>
                <TH className="text-right">비용</TH>
                <TH className="text-right">ms</TH>
              </TR>
            </THead>
            <TBody>
              {list.items.map((r) => (
                <Fragment key={r.run_id}>
                  <RunRow run={r} open={openRun === r.run_id} onToggle={() => setOpenRun(openRun === r.run_id ? null : r.run_id)} />
                  {openRun === r.run_id ? (
                    <tr>
                      <td colSpan={9} className="bg-muted/20 p-3">
                        <RunDetail runId={r.run_id} />
                      </td>
                    </tr>
                  ) : null}
                </Fragment>
              ))}
            </TBody>
          </Table>
        ) : list && list.trace_enabled ? (
          <p className="rounded-md border border-dashed bg-muted/30 p-4 text-center text-sm text-muted-foreground">
            아직 기록된 실행이 없습니다. 챗봇에 질문하면 여기에 쌓입니다.
          </p>
        ) : null}
      </CardContent>
    </Card>
  );
}


function RunRow({ run, open, onToggle }: { run: AgentRun; open: boolean; onToggle: () => void }) {
  const hasTokens = run.input_tokens + run.output_tokens > 0;
  return (
    <TR className="cursor-pointer hover:bg-muted/40" onClick={onToggle}>
      <TD>{open ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}</TD>
      <TD className="whitespace-nowrap text-xs">{fmtDateTime(run.started_at)}</TD>
      <TD className="text-xs">
        {ENTRY_LABEL[run.entry] ?? run.entry}
        {run.audience_cd ? <span className="ml-1 text-muted-foreground">({run.audience_cd})</span> : null}
      </TD>
      <TD className="max-w-[280px] truncate text-xs" title={run.request_summary ?? ""}>{run.request_summary ?? "-"}</TD>
      <TD className="font-mono text-[11px]">{run.route ?? "-"}</TD>
      <TD className="text-xs">
        <Badge variant={STATUS_VARIANT[run.status] ?? "default"}>{run.status}</Badge>
        <span className="ml-1 font-mono text-[11px] text-muted-foreground">{run.outcome ?? ""}</span>
      </TD>
      <TD className="text-right font-mono text-[11px]">
        {hasTokens ? `${fmtNumber(run.input_tokens)} / ${fmtNumber(run.output_tokens)}` : "-"}
      </TD>
      <TD className="text-right text-[11px]">{fmtCost(run.cost_usd, hasTokens)}</TD>
      <TD className="text-right font-mono text-[11px]">{run.duration_ms ?? "-"}</TD>
    </TR>
  );
}


function RunDetail({ runId }: { runId: string }) {
  const [detail, setDetail] = useState<AgentRunDetail | null>(null);
  const [graph, setGraph] = useState<AgentGraphResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    (async () => {
      try {
        const [d, g] = await Promise.all([
          api.get<AgentRunDetail>(`/api/admin/agent-runs/${runId}`),
          api.get<AgentGraphResponse>(`/api/admin/agent-runs/graph?run_id=${runId}`),
        ]);
        setDetail(d);
        setGraph(g);
      } catch (err) {
        setError(err instanceof Error ? err.message : "실행 상세를 불러오지 못했습니다.");
      }
    })();
  }, [runId]);

  if (error) return <p className="text-sm text-destructive">{error}</p>;
  if (!detail) return <div className="flex justify-center p-4"><Spinner /></div>;

  return (
    <div className="space-y-4 text-xs">
      <div className="flex flex-wrap gap-x-4 gap-y-1 text-[10px] text-muted-foreground">
        <span>run_id: <span className="font-mono">{detail.run_id}</span></span>
        {detail.user_ref ? <span>사용자: {detail.user_ref}</span> : null}
        {detail.session_id ? <span>세션: {detail.session_id}</span> : null}
        {detail.llm_call_ids.length > 0 ? (
          <a className="text-primary underline" href={`/ai-calls?run=${detail.run_id}`}>
            AI 호출 {detail.llm_call_ids.length}건 보기 →
          </a>
        ) : null}
        {detail.error ? <span className="text-destructive">오류: {detail.error}</span> : null}
      </div>

      {detail.entry === "chat" && graph ? (
        <div>
          <div className="mb-1 text-[10px] font-medium uppercase tracking-wide text-muted-foreground">
            실행 흐름 (파란 노드 = 이번 요청이 지나간 곳)
          </div>
          <MermaidView code={graph.mermaid} />
        </div>
      ) : null}

      <StepTable steps={detail.steps} />

      {detail.children.map((c) => (
        <div key={c.run_id} className="rounded border p-2">
          <div className="mb-2 flex items-center gap-2 text-[11px]">
            <Badge variant="primary">이어진 실행</Badge>
            <span>{ENTRY_LABEL[c.entry] ?? c.entry}</span>
            <Badge variant={STATUS_VARIANT[c.status] ?? "default"}>{c.status}</Badge>
            <span className="font-mono text-muted-foreground">{c.outcome}</span>
            <span className="text-muted-foreground">
              토큰 {fmtNumber(c.input_tokens)} / {fmtNumber(c.output_tokens)} · {fmtCost(c.cost_usd, c.input_tokens + c.output_tokens > 0)}
            </span>
          </div>
          <StepTable steps={c.steps} />
        </div>
      ))}
    </div>
  );
}


function StepTable({ steps }: { steps: AgentStep[] }) {
  const [open, setOpen] = useState<string | null>(null);
  const depth = (s: AgentStep): number => {
    let d = 0;
    let p = s.parent_step_id;
    while (p && d < 5) {
      const parent = steps.find((x) => x.step_id === p);
      p = parent?.parent_step_id ?? null;
      d += 1;
    }
    return d;
  };
  return (
    <Table>
      <THead>
        <TR>
          <TH className="w-8">#</TH>
          <TH>단계</TH>
          <TH>에이전트</TH>
          <TH>모델</TH>
          <TH className="text-right">토큰</TH>
          <TH className="text-right">비용</TH>
          <TH className="text-right">ms</TH>
        </TR>
      </THead>
      <TBody>
        {steps.map((s) => {
          const hasTokens = (s.input_tokens ?? 0) + (s.output_tokens ?? 0) > 0;
          return (
            <Fragment key={s.step_id}>
              <TR className="cursor-pointer hover:bg-muted/40" onClick={() => setOpen(open === s.step_id ? null : s.step_id)}>
                <TD className="font-mono text-[11px]">{s.seq}</TD>
                <TD>
                  <span style={{ paddingLeft: `${depth(s) * 14}px` }} className="inline-flex items-center gap-1">
                    <span className={`rounded px-1.5 py-0.5 text-[10px] ${KIND_STYLE[s.kind] ?? ""}`}>{s.kind}</span>
                    <span className="font-mono text-[11px]">{s.name}</span>
                    {s.error ? <Badge variant="destructive">오류</Badge> : null}
                  </span>
                </TD>
                <TD className="font-mono text-[11px]">{s.agent_id ?? "-"}</TD>
                <TD className="font-mono text-[11px]">{s.model ? `${s.provider ?? ""}:${s.model}` : "-"}</TD>
                <TD className="text-right font-mono text-[11px]">
                  {hasTokens ? `${fmtNumber(s.input_tokens ?? 0)} / ${fmtNumber(s.output_tokens ?? 0)}` : "-"}
                </TD>
                <TD className="text-right text-[11px]">{s.kind === "llm" ? fmtCost(s.cost_usd, hasTokens) : "-"}</TD>
                <TD className="text-right font-mono text-[11px]">{s.latency_ms ?? "-"}</TD>
              </TR>
              {open === s.step_id ? (
                <tr>
                  <td colSpan={7} className="bg-card p-2">
                    <div className="grid gap-2 md:grid-cols-2">
                      <SummaryBlock label="받은 내용 (가린 요약)" text={s.input_summary} />
                      <SummaryBlock label="낸 결과 (가린 요약)" text={s.output_summary} />
                    </div>
                    {s.error ? <SummaryBlock label="오류" text={s.error} /> : null}
                  </td>
                </tr>
              ) : null}
            </Fragment>
          );
        })}
      </TBody>
    </Table>
  );
}


function SummaryBlock({ label, text }: { label: string; text: string | null }) {
  return (
    <div>
      <div className="mb-1 text-[10px] font-medium uppercase tracking-wide text-muted-foreground">{label}</div>
      <pre className="whitespace-pre-wrap rounded border bg-muted/20 p-2 text-[11px] leading-snug">{text || "-"}</pre>
    </div>
  );
}


function UsagePanel({ usage, days, onDays }: { usage: AgentUsageResponse | null; days: number; onDays: (d: number) => void }) {
  return (
    <div className="rounded-md border p-3">
      <div className="mb-2 flex items-center justify-between">
        <span className="text-xs font-medium">에이전트별 · 모델별 LLM 사용량</span>
        <div className="flex gap-1">
          {[1, 7, 30].map((d) => (
            <Button key={d} size="sm" variant={days === d ? "default" : "outline"} onClick={() => onDays(d)}>
              {d === 1 ? "오늘" : `${d}일`}
            </Button>
          ))}
        </div>
      </div>
      {usage && usage.totals ? (
        <>
          <div className="mb-2 flex flex-wrap gap-4 text-xs">
            <span>실행 {fmtNumber(usage.totals.runs)}건</span>
            <span>토큰 {fmtNumber(usage.totals.input_tokens)} / {fmtNumber(usage.totals.output_tokens)}</span>
            <span>
              비용 {usage.totals.cost_unknown_calls > 0
                ? `${PRICE_UNKNOWN} (${fmtNumber(usage.totals.cost_unknown_calls)}건)`
                : fmtCost(usage.totals.cost_usd, true)}
            </span>
          </div>
          {usage.items.length > 0 ? (
            <Table>
              <THead>
                <TR>
                  <TH>에이전트</TH>
                  <TH>모델</TH>
                  <TH className="text-right">호출 (실패)</TH>
                  <TH className="text-right">입력 토큰</TH>
                  <TH className="text-right">출력 토큰</TH>
                  <TH className="text-right">비용</TH>
                </TR>
              </THead>
              <TBody>
                {usage.items.map((u) => (
                  <TR key={`${u.agent_id}-${u.provider}-${u.model}`}>
                    <TD className="font-mono text-[11px]">{u.agent_id}</TD>
                    <TD className="font-mono text-[11px]">{u.provider}:{u.model}</TD>
                    <TD className="text-right font-mono text-[11px]">{fmtNumber(u.calls)} ({fmtNumber(u.failed)})</TD>
                    <TD className="text-right font-mono text-[11px]">{fmtNumber(u.input_tokens)}</TD>
                    <TD className="text-right font-mono text-[11px]">{fmtNumber(u.output_tokens)}</TD>
                    <TD className="text-right text-[11px]">
                      {u.cost_unknown_calls > 0 ? PRICE_UNKNOWN : fmtCost(u.cost_usd, u.input_tokens + u.output_tokens > 0)}
                    </TD>
                  </TR>
                ))}
              </TBody>
            </Table>
          ) : (
            <p className="text-xs text-muted-foreground">이 기간에 LLM 호출이 없습니다.</p>
          )}
        </>
      ) : (
        <p className="text-xs text-muted-foreground">사용량을 불러오지 못했거나 실행 기록이 꺼져 있습니다.</p>
      )}
    </div>
  );
}


// mermaid 는 이 카드를 펼칠 때만 불러온다(동적 import — 관리자 화면 첫 로드 크기 유지).
let mermaidReady: Promise<typeof import("mermaid").default> | null = null;

function loadMermaid() {
  if (!mermaidReady) {
    mermaidReady = import("mermaid").then((m) => {
      m.default.initialize({ startOnLoad: false, securityLevel: "strict", theme: "neutral" });
      return m.default;
    });
  }
  return mermaidReady;
}

function MermaidView({ code }: { code: string }) {
  const ref = useRef<HTMLDivElement>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let alive = true;
    (async () => {
      try {
        const mermaid = await loadMermaid();
        const { svg } = await mermaid.render(`agent-graph-${Math.random().toString(36).slice(2)}`, code);
        if (alive && ref.current) ref.current.innerHTML = svg;
      } catch {
        if (alive) setFailed(true);
      }
    })();
    return () => {
      alive = false;
    };
  }, [code]);
  if (failed) {
    return <pre className="overflow-x-auto rounded border bg-muted/20 p-2 text-[10px]">{code}</pre>;
  }
  return <div ref={ref} className="overflow-x-auto rounded border bg-white p-2 [&_svg]:mx-auto [&_svg]:max-h-[520px]" />;
}
