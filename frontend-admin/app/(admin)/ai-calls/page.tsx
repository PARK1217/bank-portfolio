"use client";

// 「AI 호출 기록」 — /api/admin/ai-calls (공통 작업 8)
// LLM 시도 1건 = 1줄: 실패·2순위 대체·캐시 적중·시험 호출까지. 실행 id 로 같은 요청의 시도를 묶는다.
// 원문 저장 원칙: 데모·관리자·자동 작업 호출만 가린 원문(30일), 실제 회원 호출은 숫자·구조만. 원문 열람은 ADMIN 만.
// 탭: 호출 목록 / 자동 작업(이상거래 설명·답변 평가·모델 시험 호출).

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Check, ChevronDown, ChevronRight, Copy, ListTree, RefreshCw } from "lucide-react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Spinner } from "@/components/ui/spinner";
import { Table, TBody, TD, TH, THead, TR } from "@/components/ui/table";
import {
  api,
  type AiCallDetail,
  type AiCallItem,
  type AiCallListResponse,
  type AiJob,
  type AiJobsResponse,
  type FxRate,
} from "@/lib/api";
import { fmtDateTime, fmtNumber } from "@/lib/utils";
import { fmtKrw, fmtRateDate, fmtUsd } from "@/lib/money";

const AGENT_LABEL: Record<string, string> = {
  faq_agent: "약관·FAQ 상담",
  router: "안내(재분류)",
  fds_explain_agent: "이상거래 설명",
  faq_draft_agent: "FAQ 초안",
  answer_eval_agent: "답변 평가",
  query_rewrite: "질문 다시 쓰기",
  model_check: "모델 시험 호출",
};

const OWNER_LABEL: Record<string, string> = {
  admin: "관리자",
  member: "회원",
  demo: "데모",
  system: "자동 작업",
};

const ERROR_LABEL: Record<string, string> = {
  no_credit: "크레딧 없음",
  rate_limited: "요청 몰림",
  quota: "한도 소진",
  timeout: "시간 초과",
  no_model: "없는 모델",
  bad_key: "키 문제",
  empty: "빈 답",
  error: "호출 실패",
};

const RAW_REASON: Record<string, string> = {
  member: "회원 호출이라 원문을 저장하지 않습니다(숫자·구조만).",
  purged: "보관 기간(30일)이 지나 원문을 비웠습니다.",
  no_permission: "원문은 ADMIN 권한만 볼 수 있습니다(감사 계정은 숫자·구조만).",
  none: "원문이 없습니다(이전 기록).",
};

function agentName(id: string | null, purpose?: string | null): string {
  if (!id) return purpose ?? "-";
  return AGENT_LABEL[id] ?? id;
}

function money(usd: number | null | undefined, fx: FxRate | null | undefined): string {
  const krw = fmtKrw(usd, fx?.rate ?? null);
  return krw ? `${krw} (${fmtUsd(usd)})` : fmtUsd(usd);
}

function StatusBadge({ status, errorKind, fallback }: { status: string | null; errorKind: string | null; fallback?: boolean }) {
  if (status === "OK") {
    return fallback ? <Badge variant="warning">성공·대체</Badge> : <Badge variant="success">성공</Badge>;
  }
  if (status === "EMPTY") return <Badge variant="warning">빈 답</Badge>;
  return <Badge variant="destructive">{errorKind ? ERROR_LABEL[errorKind] ?? errorKind : "실패"}</Badge>;
}

// ---------------------------------------------------------------------------

export default function AiCallsPage() {
  const [tab, setTab] = useState<"calls" | "jobs">("calls");
  const [runFilter, setRunFilter] = useState<string | null>(null);

  useEffect(() => {
    const p = new URLSearchParams(window.location.search);
    const run = p.get("run");
    if (run) setRunFilter(run);
    if (p.get("tab") === "jobs") setTab("jobs");
  }, []);

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-xl font-semibold flex items-center gap-2">
          <ListTree className="h-5 w-5 text-primary" /> AI 호출 기록
        </h1>
        <p className="text-sm text-muted-foreground mt-1">
          AI 호출 하나하나를 무엇을 보냈고 무엇이 돌아왔는지까지 따라갑니다. 실패한 시도와 2순위 대체도 한 줄씩 남습니다.
          원문은 데모·관리자·자동 작업 호출만 개인정보를 가려 30일 보관하고, 실제 회원 호출은 숫자·구조만 남깁니다.
        </p>
      </div>
      <div className="flex gap-2">
        <Button size="sm" variant={tab === "calls" ? "default" : "outline"} onClick={() => setTab("calls")}>
          호출 목록
        </Button>
        <Button size="sm" variant={tab === "jobs" ? "default" : "outline"} onClick={() => setTab("jobs")}>
          자동 작업
        </Button>
      </div>
      {tab === "calls" ? (
        <CallsTab runFilter={runFilter} onClearRun={() => setRunFilter(null)} />
      ) : (
        <JobsTab onOpenRun={(id) => { setRunFilter(id); setTab("calls"); }} />
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// 호출 목록
// ---------------------------------------------------------------------------

function CallsTab({ runFilter, onClearRun }: { runFilter: string | null; onClearRun: () => void }) {
  const [days, setDays] = useState(7);
  const [agent, setAgent] = useState("");
  const [owner, setOwner] = useState("");
  const [model, setModel] = useState("");
  const [status, setStatus] = useState("");
  const [auto, setAuto] = useState("");
  const [fallback, setFallback] = useState(false);
  const [offset, setOffset] = useState(0);
  const [data, setData] = useState<AiCallListResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [openId, setOpenId] = useState<number | null>(null);
  const seq = useRef(0); // 늦게 도착한 이전 요청 응답이 새 결과를 덮지 않게
  const limit = 50;

  const query = useMemo(() => {
    const q = new URLSearchParams({ days: String(days), limit: String(limit), offset: String(offset) });
    if (agent) q.set("agent_id", agent);
    if (owner) q.set("owner_type", owner);
    if (model) q.set("model", model);
    if (status) q.set("status", status);
    if (auto) q.set("auto", auto);
    if (fallback) q.set("fallback", "true");
    if (runFilter) q.set("run_id", runFilter);
    return q.toString();
  }, [days, agent, owner, model, status, auto, fallback, offset, runFilter]);

  const load = useCallback(async () => {
    const my = ++seq.current;
    setLoading(true);
    setError(null);
    try {
      const res = await api.get<AiCallListResponse>(`/api/admin/ai-calls?${query}`);
      if (my === seq.current) setData(res);
    } catch (err) {
      if (my === seq.current) setError(err instanceof Error ? err.message : "AI 호출 기록을 불러오지 못했습니다.");
    } finally {
      if (my === seq.current) setLoading(false);
    }
  }, [query]);

  useEffect(() => {
    void load();
  }, [load]);

  const sel = "h-8 rounded-md border bg-background px-2 text-xs";
  const reset = () => setOffset(0);

  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="text-base flex items-center justify-between">
          <span>호출 목록</span>
          <Button size="sm" variant="outline" onClick={() => void load()} disabled={loading}>
            <RefreshCw className="h-3.5 w-3.5 mr-1" /> 새로고침
          </Button>
        </CardTitle>
        <CardDescription>
          한 줄 = LLM 시도 1번. 「성공·대체」는 1순위 모델이 실패해 다음 순위 모델이 답한 줄입니다.
          {data?.fx ? ` 원화는 한국은행 ECOS 매매기준율 ${fmtNumber(data.fx.rate)}원(기준일 ${fmtRateDate(data.fx.date)}).` : ""}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="flex flex-wrap gap-2 items-center">
          <select className={sel} value={days} onChange={(e) => { setDays(Number(e.target.value)); reset(); }}>
            <option value={1}>오늘·어제(1일)</option>
            <option value={7}>최근 7일</option>
            <option value={30}>최근 30일</option>
            <option value={90}>최근 90일</option>
          </select>
          <select className={sel} value={agent} onChange={(e) => { setAgent(e.target.value); reset(); }}>
            <option value="">기능 전체</option>
            {(data?.facets.agents ?? []).map((a) => (
              <option key={a} value={a}>{agentName(a)}</option>
            ))}
          </select>
          <select className={sel} value={owner} onChange={(e) => { setOwner(e.target.value); reset(); }}>
            <option value="">사용자 구분 전체</option>
            {Object.entries(OWNER_LABEL).map(([k, v]) => (
              <option key={k} value={k}>{v}</option>
            ))}
          </select>
          <select className={sel} value={model} onChange={(e) => { setModel(e.target.value); reset(); }}>
            <option value="">모델 전체</option>
            {(data?.facets.models ?? []).map((m) => (
              <option key={m} value={m}>{m}</option>
            ))}
          </select>
          <select className={sel} value={status} onChange={(e) => { setStatus(e.target.value); reset(); }}>
            <option value="">성공·실패 전체</option>
            <option value="ok">성공만</option>
            <option value="error">실패만</option>
          </select>
          <select className={sel} value={auto} onChange={(e) => { setAuto(e.target.value); reset(); }}>
            <option value="">자동 작업 포함</option>
            <option value="true">자동 작업만</option>
            <option value="false">자동 작업 빼기</option>
          </select>
          <label className="flex items-center gap-1 text-xs">
            <input type="checkbox" checked={fallback} onChange={(e) => { setFallback(e.target.checked); reset(); }} />
            2순위 대체만
          </label>
          {runFilter ? (
            <Badge variant="primary" className="gap-1">
              실행 {runFilter.slice(0, 8)}…
              <button type="button" className="ml-1 underline" onClick={onClearRun}>풀기</button>
            </Badge>
          ) : null}
        </div>

        {error ? <p className="text-sm text-destructive">{error}</p> : null}
        {data && !data.enabled ? (
          <p className="text-sm text-muted-foreground">
            호출 기록 칸이 아직 없습니다. DB 에 <code>db/32_ai_call_log.sql</code> 을 적용하면 켜집니다.
          </p>
        ) : null}
        {loading && !data ? <div className="flex justify-center p-6"><Spinner /></div> : null}

        {data?.enabled ? (
          <>
            <Table>
              <THead>
                <TR>
                  <TH>시각</TH>
                  <TH>기능</TH>
                  <TH>사용자</TH>
                  <TH>모델(순위)</TH>
                  <TH className="text-right">입력/출력 토큰</TH>
                  <TH className="text-right">비용</TH>
                  <TH className="text-right">시간</TH>
                  <TH>상태</TH>
                </TR>
              </THead>
              <TBody>
                {data.items.length === 0 ? (
                  <TR>
                    <TD colSpan={8} className="text-center text-muted-foreground py-6">기록이 없습니다.</TD>
                  </TR>
                ) : null}
                {data.items.map((it) => (
                  <CallRow
                    key={it.llm_call_id}
                    it={it}
                    fx={data.fx}
                    open={openId === it.llm_call_id}
                    onToggle={() => setOpenId(openId === it.llm_call_id ? null : it.llm_call_id)}
                    onOpen={(id) => setOpenId(id)}
                  />
                ))}
              </TBody>
            </Table>
            <div className="flex items-center justify-between text-xs text-muted-foreground">
              <span>
                {fmtNumber(data.total)}건 중 {data.total ? offset + 1 : 0}–{Math.min(offset + limit, data.total)}
              </span>
              <div className="flex gap-2">
                <Button size="sm" variant="outline" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - limit))}>
                  이전
                </Button>
                <Button size="sm" variant="outline" disabled={offset + limit >= data.total} onClick={() => setOffset(offset + limit)}>
                  다음
                </Button>
              </div>
            </div>
          </>
        ) : null}
      </CardContent>
    </Card>
  );
}

function CallRow({ it, fx, open, onToggle, onOpen }: {
  it: AiCallItem; fx: FxRate | null; open: boolean; onToggle: () => void; onOpen: (id: number) => void;
}) {
  return (
    <>
      <TR className="cursor-pointer hover:bg-muted/40" onClick={onToggle}>
        <TD className="whitespace-nowrap text-xs">
          <span className="inline-flex items-center gap-1">
            {open ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
            {fmtDateTime(it.called_at)}
          </span>
        </TD>
        <TD className="text-xs">
          {agentName(it.agent_id, it.purpose_cd)}
          {it.auto ? <Badge variant="muted" className="ml-1">자동</Badge> : null}
          {it.cache_hit ? <Badge variant="muted" className="ml-1">캐시</Badge> : null}
        </TD>
        <TD className="text-xs">{it.owner_type ? OWNER_LABEL[it.owner_type] ?? it.owner_type : "-"}</TD>
        <TD className="text-xs font-mono">
          {it.model ?? "-"}
          {it.model_rank ? <span className="text-muted-foreground"> ({it.model_rank}순위)</span> : null}
        </TD>
        <TD className="text-right text-xs num-tabular">
          {fmtNumber(it.input_tokens)} / {fmtNumber(it.output_tokens)}
        </TD>
        <TD className="text-right text-xs num-tabular">{it.status === "OK" || it.cost_usd ? money(it.cost_usd, fx) : "-"}</TD>
        <TD className="text-right text-xs num-tabular">{it.latency_ms != null ? `${fmtNumber(it.latency_ms)}ms` : "-"}</TD>
        <TD><StatusBadge status={it.status} errorKind={it.error_kind} fallback={it.fallback} /></TD>
      </TR>
      {open ? (
        <TR>
          <TD colSpan={8} className="bg-muted/20">
            <CallDetail id={it.llm_call_id} onOpen={onOpen} />
          </TD>
        </TR>
      ) : null}
    </>
  );
}

// ---------------------------------------------------------------------------
// 호출 상세 — 언제·누가 / 보낸 것 / 받은 것 / 출처 / 결과
// ---------------------------------------------------------------------------

function CallDetail({ id, onOpen }: { id: number; onOpen: (id: number) => void }) {
  const [d, setD] = useState<AiCallDetail | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setD(null);
    void (async () => {
      try {
        setD(await api.get<AiCallDetail>(`/api/admin/ai-calls/${id}`));
      } catch (err) {
        setError(err instanceof Error ? err.message : "상세를 불러오지 못했습니다.");
      }
    })();
  }, [id]);

  if (error) return <p className="text-sm text-destructive">{error}</p>;
  if (!d) return <div className="flex justify-center p-4"><Spinner /></div>;

  const rawMissing = d.raw_reason ? RAW_REASON[d.raw_reason] : null;
  const idx = d.siblings.findIndex((s) => s.llm_call_id === d.llm_call_id);
  const prev = idx > 0 ? d.siblings[idx - 1] : null;
  const next = idx >= 0 && idx < d.siblings.length - 1 ? d.siblings[idx + 1] : null;

  return (
    <div className="space-y-3 text-xs p-2">
      <Section title="언제·누가·어디서" defaultOpen>
        <Grid rows={[
          ["시각", fmtDateTime(d.called_at)],
          ["기능", `${agentName(d.agent_id, d.purpose_cd)}${d.agent_id ? ` (${d.agent_id})` : ""}`],
          ["사용자 구분(내용 주인)", d.owner_type ? OWNER_LABEL[d.owner_type] ?? d.owner_type : "-"],
          ["화면", d.audience_cd === "ADMIN" ? "관리자 업무 도우미" : d.audience_cd === "USER" ? "고객 챗봇" : "-"],
          ["실행 id", d.run ? `${d.run.run_id} (${d.run.entry ?? "-"} · ${d.run.route ?? "-"} · ${d.run.outcome ?? "-"})` : "없음(실행 밖 호출)"],
          ["이어진 실행", d.run?.parent_run_id ?? "-"],
        ]} />
        {d.siblings.length > 1 ? (
          <div className="mt-2">
            <div className="text-[10px] text-muted-foreground mb-1">같은 실행의 AI 호출 ({d.siblings.length}건)</div>
            <div className="flex flex-wrap gap-1">
              {d.siblings.map((s) => (
                <button
                  key={s.llm_call_id}
                  type="button"
                  onClick={() => onOpen(s.llm_call_id)}
                  className={`rounded border px-2 py-0.5 ${s.llm_call_id === d.llm_call_id ? "border-primary text-primary" : ""}`}
                >
                  #{s.llm_call_id} {agentName(s.agent_id)} · {s.model ?? "-"}
                  {s.model_rank ? ` ${s.model_rank}순위` : ""} · {s.status === "OK" ? "성공" : ERROR_LABEL[s.error_kind ?? ""] ?? s.status}
                </button>
              ))}
            </div>
            <div className="flex gap-2 mt-1">
              {prev ? <Button size="sm" variant="outline" onClick={() => onOpen(prev.llm_call_id)}>← 앞 호출</Button> : null}
              {next ? <Button size="sm" variant="outline" onClick={() => onOpen(next.llm_call_id)}>뒤 호출 →</Button> : null}
            </div>
          </div>
        ) : null}
      </Section>

      <Section title="보낸 것" defaultOpen>
        <Grid rows={[
          ["모델", `${d.provider ?? "-"} · ${d.model ?? "-"}${d.model_rank ? ` (${d.model_rank}순위)` : ""}`],
          ["설정", d.settings ? settingsText(d.settings) : "-"],
        ]} />
        {d.system_prompt ? (
          <TextBlock
            label={`시스템 프롬프트 · 버전 #${(d.system_prompt.hash ?? "").slice(0, 8)} (이 버전으로 ${fmtNumber(d.system_prompt.uses)}번 호출, 처음 ${fmtDateTime(d.system_prompt.first_seen)})`}
            text={d.system_prompt.text ?? ""}
          />
        ) : null}
        {d.raw_question ? <TextBlock label="사용자 입력(가림)" text={d.raw_question} /> : null}
        {d.rewritten_query ? <TextBlock label="검색용으로 다시 쓴 질문" text={d.rewritten_query} /> : null}
        {d.user_prompt ? <TextBlock label="보낸 사용자 프롬프트(가림)" text={d.user_prompt} /> : null}
        {rawMissing ? <ShapeNote reason={rawMissing} shape={d.text_shape} /> : null}
        {d.tools.length > 0 ? (
          <div>
            <div className="text-[10px] text-muted-foreground mb-1">같은 실행에서 부른 도구(코드가 부름)</div>
            <ul className="space-y-0.5">
              {d.tools.map((t, i) => (
                <li key={i} className="font-mono text-[11px]">
                  {t.name}{t.output ? ` → ${t.output}` : ""}{t.latency_ms != null ? ` (${t.latency_ms}ms)` : ""}
                </li>
              ))}
            </ul>
          </div>
        ) : null}
      </Section>

      <Section title="받은 것" defaultOpen>
        {d.response_text ? <TextBlock label="출력 원문(가림)" text={d.response_text} /> : null}
        {d.output_json ? <TextBlock label="구조화 출력(JSON)" text={JSON.stringify(d.output_json, null, 2)} mono /> : null}
        {!d.response_text && !d.output_json ? (
          <p className="text-muted-foreground">
            {d.status !== "OK" ? "답을 받지 못했습니다." : rawMissing ?? "원문 없음"}
            {d.text_shape?.output_chars != null ? ` (출력 ${fmtNumber(d.text_shape.output_chars as number)}자)` : ""}
          </p>
        ) : null}
      </Section>

      <Section title={`출처${d.retrieved_context?.length ? ` (${d.retrieved_context.length}개)` : ""}`}>
        {d.retrieved_context && d.retrieved_context.length > 0 ? (
          <Table>
            <THead>
              <TR><TH>#</TH><TH>문서 id</TH><TH>제목</TH><TH>구분</TH><TH className="text-right">거리</TH></TR>
            </THead>
            <TBody>
              {d.retrieved_context.map((c) => (
                <TR key={c.rank}>
                  <TD>{c.rank}</TD>
                  <TD className="font-mono">AI_FAQ:{c.faq_id}</TD>
                  <TD>{c.question ?? "-"}</TD>
                  <TD>{c.source_tag ?? c.category ?? "-"}</TD>
                  <TD className="text-right num-tabular">{c.distance?.toFixed(3)}</TD>
                </TR>
              ))}
            </TBody>
          </Table>
        ) : (
          <p className="text-muted-foreground">이 호출에 붙은 검색 근거가 없습니다.</p>
        )}
      </Section>

      <Section title="결과" defaultOpen>
        <Grid rows={[
          ["상태", d.status === "OK" ? (d.fallback ? "성공 — 1순위 실패로 대체 모델이 답함" : "성공") : `실패 — ${ERROR_LABEL[d.error_kind ?? ""] ?? d.error_kind ?? d.status}`],
          ["토큰", `입력 ${fmtNumber(d.input_tokens)} · 출력 ${fmtNumber(d.output_tokens)}${d.cache_read_tokens ? ` · 캐시 읽기 ${fmtNumber(d.cache_read_tokens)}` : ""}${d.cache_write_tokens ? ` · 캐시 쓰기 ${fmtNumber(d.cache_write_tokens)}` : ""}`],
          ["비용", money(d.cost_usd, d.fx)],
          ["걸린 시간", d.latency_ms != null ? `${fmtNumber(d.latency_ms)}ms` : "-"],
          ["답변 캐시", d.cache_hit ? "적중(LLM 호출 없음)" : "아님"],
          ["잘림", d.truncated ? "원문이 호출당 상한(64KB)을 넘어 잘림" : "아님"],
        ]} />
        {d.error_message ? <TextBlock label="오류 원문(가림)" text={d.error_message} mono /> : null}
        {d.evaluation ? (
          <p className="text-muted-foreground">
            답변 평가: 근거 충실 {fmt2(d.evaluation.faithfulness)} · 질문 관련 {fmt2(d.evaluation.answer_relevancy)} ·
            근거 정밀 {fmt2(d.evaluation.context_precision)} · 근거 재현 {fmt2(d.evaluation.context_recall)}
          </p>
        ) : null}
      </Section>
    </div>
  );
}

function fmt2(v: number | null | undefined): string {
  return v == null ? "-" : v.toFixed(2);
}

function settingsText(s: Record<string, unknown>): string {
  const parts: string[] = [];
  if (s.max_tokens != null) parts.push(`최대 토큰 ${s.max_tokens}${s.requested_max_tokens != null && s.requested_max_tokens !== s.max_tokens ? `(요청 ${s.requested_max_tokens})` : ""}`);
  parts.push(`생각 깊이 ${s.reasoning_effort ?? "보내지 않음"}`);
  parts.push(`온도 ${s.temperature ?? "보내지 않음(모델 기본)"}`);
  if (s.timeout_s != null) parts.push(`제한 시간 ${s.timeout_s}초`);
  if (s.user_choice) parts.push("사용자가 고른 모델");
  return parts.join(" · ");
}

function ShapeNote({ reason, shape }: { reason: string; shape: Record<string, unknown> | null }) {
  const labels: Record<string, string> = {
    system_chars: "시스템 프롬프트", user_chars: "사용자 프롬프트", question_chars: "질문",
    rewritten_query_chars: "다시 쓴 질문", output_chars: "출력", context_chunks: "근거 조각",
  };
  const items = Object.entries(shape ?? {})
    .filter(([k]) => k in labels)
    .map(([k, v]) => `${labels[k]} ${fmtNumber(v as number)}${k === "context_chunks" ? "개" : "자"}`);
  const keys = (shape?.output_json_keys as string[] | undefined) ?? null;
  return (
    <div className="rounded border border-dashed p-2 text-muted-foreground">
      <div>{reason}</div>
      {items.length ? <div className="mt-1">보낸·받은 크기: {items.join(" · ")}</div> : null}
      {keys ? <div className="mt-1">출력 JSON 키: {keys.join(", ")}</div> : null}
    </div>
  );
}

function Section({ title, children, defaultOpen = false }: { title: string; children: React.ReactNode; defaultOpen?: boolean }) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <div className="rounded border bg-card">
      <button type="button" className="w-full flex items-center gap-1 px-2 py-1.5 font-medium" onClick={() => setOpen(!open)}>
        {open ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
        {title}
      </button>
      {open ? <div className="px-3 pb-3 space-y-2">{children}</div> : null}
    </div>
  );
}

function Grid({ rows }: { rows: [string, string][] }) {
  return (
    <dl className="grid grid-cols-[10rem_1fr] gap-x-3 gap-y-1">
      {rows.map(([k, v]) => (
        <div key={k} className="contents">
          <dt className="text-muted-foreground">{k}</dt>
          <dd className="break-all">{v}</dd>
        </div>
      ))}
    </dl>
  );
}

function TextBlock({ label, text, mono = false }: { label: string; text: string; mono?: boolean }) {
  const long = text.length > 600;
  const [open, setOpen] = useState(!long);
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      /* 복사 권한이 없으면 무시 */
    }
  };
  return (
    <div>
      <div className="mb-1 flex items-center gap-2 text-[10px] text-muted-foreground">
        <span className="font-medium">{label}</span>
        <span>({fmtNumber(text.length)}자)</span>
        <button type="button" className="inline-flex items-center gap-0.5 underline" onClick={() => void copy()}>
          {copied ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3" />} 복사
        </button>
        {long ? (
          <button type="button" className="underline" onClick={() => setOpen(!open)}>{open ? "접기" : "펼치기"}</button>
        ) : null}
      </div>
      <pre className={`overflow-x-auto whitespace-pre-wrap rounded border bg-background p-2 text-[11px] leading-snug ${mono ? "font-mono" : ""} ${open ? "" : "max-h-24 overflow-hidden"}`}>
        {text}
      </pre>
    </div>
  );
}

// ---------------------------------------------------------------------------
// 자동 작업
// ---------------------------------------------------------------------------

function JobsTab({ onOpenRun }: { onOpenRun: (runId: string) => void }) {
  const [days, setDays] = useState(7);
  const [data, setData] = useState<AiJobsResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setData(await api.get<AiJobsResponse>(`/api/admin/ai-calls/jobs?days=${days}`));
    } catch (err) {
      setError(err instanceof Error ? err.message : "자동 작업 기록을 불러오지 못했습니다.");
    } finally {
      setLoading(false);
    }
  }, [days]);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <div className="space-y-4">
      <div className="flex items-center gap-2">
        <select className="h-8 rounded-md border bg-background px-2 text-xs" value={days} onChange={(e) => setDays(Number(e.target.value))}>
          <option value={1}>최근 1일</option>
          <option value={7}>최근 7일</option>
          <option value={30}>최근 30일</option>
        </select>
        <Button size="sm" variant="outline" onClick={() => void load()} disabled={loading}>
          <RefreshCw className="h-3.5 w-3.5 mr-1" /> 새로고침
        </Button>
        <span className="text-xs text-muted-foreground">
          시각에 맞춰 도는 정기 AI 작업은 없고, 이벤트가 생길 때마다 도는 작업을 보여 줍니다(「발생 시각」= 그 이벤트 시각).
        </span>
      </div>
      {error ? <p className="text-sm text-destructive">{error}</p> : null}
      {loading && !data ? <div className="flex justify-center p-6"><Spinner /></div> : null}
      {data && !data.enabled ? (
        <p className="text-sm text-muted-foreground">DB 에 <code>db/32_ai_call_log.sql</code> 을 적용하면 켜집니다.</p>
      ) : null}
      {data?.jobs.map((j) => <JobCard key={j.key} job={j} fx={data.fx} onOpenRun={onOpenRun} />)}
    </div>
  );
}

function JobCard({ job, fx, onOpenRun }: { job: AiJob; fx: FxRate | null; onOpenRun: (id: string) => void }) {
  const failed = job.calls - job.calls_ok;
  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="text-base">{job.name}</CardTitle>
        <CardDescription>언제 도나: {job.trigger}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 text-xs">
        <div className="flex flex-wrap gap-x-6 gap-y-1">
          {job.runs ? (
            <span>실행 {fmtNumber(job.runs.total)}건 (성공 {fmtNumber(job.runs.ok)} · 실패 {fmtNumber(job.runs.failed)})</span>
          ) : null}
          <span>AI 호출 {fmtNumber(job.calls)}번 (성공 {fmtNumber(job.calls_ok)} · 대체 {fmtNumber(job.calls_fallback)} · 실패 {fmtNumber(failed)})</span>
          <span>토큰 {fmtNumber(job.input_tokens)} / {fmtNumber(job.output_tokens)}</span>
          <span>비용 {money(job.cost_usd ?? 0, fx)}</span>
        </div>
        {job.runs && job.runs.outcomes.length ? (
          <div className="text-muted-foreground">
            결과: {job.runs.outcomes.map((o) => `${outcomeLabel(o.outcome)} ${o.count}`).join(" · ")}
          </div>
        ) : null}
        {job.error_kinds.length ? (
          <div className="flex flex-wrap gap-1 items-center">
            <span className="text-muted-foreground">실패 원인:</span>
            {job.error_kinds.map((e) => (
              <Badge key={e.kind} variant="destructive">{ERROR_LABEL[e.kind] ?? e.kind} {e.count}</Badge>
            ))}
          </div>
        ) : null}
        {job.recent.length ? (
          <Table>
            <THead>
              <TR>
                <TH>발생 시각</TH><TH>실행 시각</TH><TH className="text-right">걸린 시간</TH><TH>결과</TH>
                <TH className="text-right">AI 호출</TH><TH className="text-right">비용</TH><TH />
              </TR>
            </THead>
            <TBody>
              {job.recent.map((r) => (
                <TR key={r.run_id}>
                  <TD className="whitespace-nowrap">{r.event_at ? fmtDateTime(r.event_at) : "-"}</TD>
                  <TD className="whitespace-nowrap">{fmtDateTime(r.started_at)}</TD>
                  <TD className="text-right num-tabular">{r.duration_ms != null ? `${fmtNumber(r.duration_ms)}ms` : "-"}</TD>
                  <TD>
                    <Badge variant={r.status === "ok" ? "success" : "destructive"}>{outcomeLabel(r.outcome)}</Badge>
                  </TD>
                  <TD className="text-right num-tabular">{r.calls}{r.failed_calls ? ` (실패 ${r.failed_calls})` : ""}</TD>
                  <TD className="text-right num-tabular">{money(r.cost_usd ?? 0, fx)}</TD>
                  <TD>
                    <Button size="sm" variant="outline" onClick={() => onOpenRun(r.run_id)}>호출 보기</Button>
                  </TD>
                </TR>
              ))}
            </TBody>
          </Table>
        ) : null}
        {job.recent_calls?.length ? (
          <Table>
            <THead>
              <TR><TH>시각</TH><TH>모델</TH><TH className="text-right">시간</TH><TH>결과</TH></TR>
            </THead>
            <TBody>
              {job.recent_calls.map((c) => (
                <TR key={c.llm_call_id}>
                  <TD className="whitespace-nowrap">{fmtDateTime(c.called_at)}</TD>
                  <TD className="font-mono">{c.provider} · {c.model}</TD>
                  <TD className="text-right num-tabular">{c.latency_ms != null ? `${fmtNumber(c.latency_ms)}ms` : "-"}</TD>
                  <TD><StatusBadge status={c.status} errorKind={c.error_kind} /></TD>
                </TR>
              ))}
            </TBody>
          </Table>
        ) : null}
        {!job.recent.length && !job.recent_calls?.length ? <p className="text-muted-foreground">아직 실행 기록이 없습니다.</p> : null}
      </CardContent>
    </Card>
  );
}

function outcomeLabel(o: string | null): string {
  const m: Record<string, string> = {
    explained: "설명함", fallback_rules: "규칙 문구로 대체", scored: "채점함", eval_failed: "채점 실패",
    exception: "예외", draft: "초안", draft_failed: "초안 실패",
  };
  return o ? m[o] ?? o : "-";
}
