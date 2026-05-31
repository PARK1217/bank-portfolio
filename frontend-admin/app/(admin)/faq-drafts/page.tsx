"use client";

import { useCallback, useEffect, useState } from "react";
import {
  Check,
  ClipboardList,
  FileText,
  Info,
  Loader2,
  Plus,
  RefreshCw,
  Sparkles,
  X,
} from "lucide-react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/badge";
import { Spinner } from "@/components/ui/spinner";
import {
  api,
  type FaqDraft,
  type FaqDraftListResponse,
  type GapCandidate,
  type GapCandidatesResponse,
} from "@/lib/api";
import { fmtDateTime, fmtNumber } from "@/lib/utils";


export default function FaqDraftsPage() {
  // 큐 갱신용 버전 토큰 — 후보에서 초안 생성하면 +1 → DraftQueueSection 재조회.
  const [queueBump, setQueueBump] = useState(0);
  const bumpQueue = useCallback(() => setQueueBump((v) => v + 1), []);

  return (
    <div className="space-y-4">
      <div className="flex items-end justify-between">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight flex items-center gap-2">
            <ClipboardList className="h-5 w-5 text-primary" />
            FAQ 초안 큐
          </h1>
          <p className="mt-1 text-sm text-muted-foreground">
            👎 + KNOWLEDGE_GAP 피드백 → LLM 초안 → 사람 승인 → AI_FAQ 반영. 챗봇 품질 개선 루프의 뒤 절반.
          </p>
        </div>
      </div>

      <Card className="border-primary/30 bg-primary/[0.03]">
        <CardContent className="flex gap-2 p-3 text-[12px] text-muted-foreground">
          <Info className="mt-0.5 h-3.5 w-3.5 shrink-0 text-primary" />
          <div className="space-y-1">
            <div>
              <span className="font-medium text-foreground">흐름</span>: 후보 질문 묶음에서{" "}
              <span className="font-mono text-[11px]">[초안 생성]</span> → 큐에 PENDING 으로 적재 → 내용 확인·수정
              후 <span className="font-mono text-[11px]">[승인]</span> 또는{" "}
              <span className="font-mono text-[11px]">[반려]</span>.
            </div>
            <div>
              <span className="font-medium text-foreground">승인 후 안내</span>: AI_FAQ 에 즉시 반영되지만 벡터
              인덱스 갱신은 별도. 검색에 노출되려면 컨테이너에서{" "}
              <span className="font-mono text-[11px]">python -m app.scripts.embed_missing</span> 을 실행해
              주세요 (비파괴·증분, 승인본만 임베딩). <span className="text-warning">build_embeddings.py 는
              TRUNCATE 라 승인본을 삭제하므로 사용 금지.</span>
            </div>
          </div>
        </CardContent>
      </Card>

      <GapCandidatesSection onDraftCreated={bumpQueue} />
      <DraftQueueSection refreshTrigger={queueBump} />
    </div>
  );
}


// ---------------------------------------------------------------------------
// KNOWLEDGE_GAP 후보 — 질문 묶음에서 초안 생성
// ---------------------------------------------------------------------------

function GapCandidatesSection({ onDraftCreated }: { onDraftCreated: () => void }) {
  const [audience, setAudience] = useState<"" | "USER" | "ADMIN">("");
  const [data, setData] = useState<GapCandidatesResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [creating, setCreating] = useState<string | null>(null); // candidate key 잠금

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const params = new URLSearchParams();
      if (audience) params.set("audience_cd", audience);
      params.set("limit", "30");
      const res = await api.get<GapCandidatesResponse>(
        `/api/admin/faq-drafts/gap-candidates?${params.toString()}`,
      );
      setData(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "후보를 불러오지 못했습니다.");
    } finally {
      setLoading(false);
    }
  }, [audience]);

  useEffect(() => {
    void load();
  }, [load]);

  async function createDraft(cand: GapCandidate) {
    setCreating(cand.question);
    try {
      await api.post("/api/admin/faq-drafts", {
        audience_cd: cand.audience_cd,
        feedback_ids: cand.feedback_ids,
        questions: [cand.question],
      });
      onDraftCreated();
      // 같은 후보가 또 떠 있을 수 있으니 후보도 재조회 (피드백은 그대로지만 사용자가 다음 묶음 보게).
      await load();
    } catch (err) {
      alert(err instanceof Error ? err.message : "초안 생성 실패");
    } finally {
      setCreating(null);
    }
  }

  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="text-base flex items-center gap-2">
          <Sparkles className="h-4 w-4 text-primary" />
          KNOWLEDGE_GAP 후보 질문
          {data ? (
            <span className="ml-1 text-xs font-normal text-muted-foreground">
              {fmtNumber(data.total)}건
            </span>
          ) : null}
        </CardTitle>
        <CardDescription>
          사용자/직원이 👎 + “이 주제 매뉴얼이 아직 없어요” 로 표시한 피드백을 그 답변의 직전 질문 기준 빈도순.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="flex flex-wrap items-center gap-2">
          <div className="flex items-center gap-1.5">
            <label className="text-[11px] font-medium text-muted-foreground">audience</label>
            <select
              value={audience}
              onChange={(e) => setAudience(e.target.value as "" | "USER" | "ADMIN")}
              className="h-8 rounded-md border border-input bg-background px-2 text-xs"
            >
              <option value="">전체</option>
              <option value="USER">USER (고객)</option>
              <option value="ADMIN">ADMIN (직원)</option>
            </select>
          </div>
          <Button variant="outline" size="sm" onClick={() => void load()} disabled={loading}>
            <RefreshCw className={`mr-1 h-3 w-3 ${loading ? "animate-spin" : ""}`} />
            새로고침
          </Button>
        </div>

        {error ? (
          <div className="rounded-md border border-destructive/50 bg-destructive/5 px-3 py-2 text-sm text-destructive">
            {error}
          </div>
        ) : loading && !data ? (
          <Spinner label="후보 불러오는 중…" />
        ) : !data || data.items.length === 0 ? (
          <p className="rounded-md border border-dashed bg-muted/30 p-6 text-center text-sm text-muted-foreground">
            KNOWLEDGE_GAP 으로 표시된 피드백이 없습니다.
          </p>
        ) : (
          <div className="space-y-1.5">
            {data.items.map((c) => {
              const key = `${c.audience_cd}::${c.question}`;
              const busy = creating === c.question;
              return (
                <div
                  key={key}
                  className="flex items-start gap-2 rounded-md border bg-card p-2.5"
                >
                  <div className="flex-1 min-w-0 space-y-1">
                    <div className="flex flex-wrap items-center gap-2 text-[10px]">
                      <Badge variant={c.audience_cd === "ADMIN" ? "warning" : "primary"}>
                        {c.audience_cd === "ADMIN" ? "직원" : "고객"}
                      </Badge>
                      <Badge variant="destructive">👎 {c.count}회</Badge>
                      <span className="text-muted-foreground">최근 {fmtDateTime(c.last_at)}</span>
                    </div>
                    <div className="whitespace-pre-wrap text-[12px] leading-snug">{c.question}</div>
                  </div>
                  <Button
                    size="sm"
                    onClick={() => void createDraft(c)}
                    disabled={busy || creating !== null}
                  >
                    {busy ? (
                      <Loader2 className="mr-1 h-3 w-3 animate-spin" />
                    ) : (
                      <Plus className="mr-1 h-3 w-3" />
                    )}
                    초안 생성
                  </Button>
                </div>
              );
            })}
          </div>
        )}
      </CardContent>
    </Card>
  );
}


// ---------------------------------------------------------------------------
// 초안 큐 — PENDING/APPROVED/REJECTED 필터 + 카드별 편집·승인·반려
// ---------------------------------------------------------------------------

const STATUS_TABS: { value: string; label: string }[] = [
  { value: "PENDING", label: "대기" },
  { value: "APPROVED", label: "승인" },
  { value: "REJECTED", label: "반려" },
  { value: "", label: "전체" },
];

function DraftQueueSection({ refreshTrigger }: { refreshTrigger: number }) {
  const [status, setStatus] = useState<string>("PENDING");
  const [data, setData] = useState<FaqDraftListResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const params = new URLSearchParams();
      if (status) params.set("status_cd", status);
      params.set("limit", "50");
      const res = await api.get<FaqDraftListResponse>(
        `/api/admin/faq-drafts?${params.toString()}`,
      );
      setData(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "초안 큐를 불러오지 못했습니다.");
    } finally {
      setLoading(false);
    }
  }, [status]);

  useEffect(() => {
    void load();
  }, [load, refreshTrigger]);

  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="text-base flex items-center gap-2">
          <FileText className="h-4 w-4 text-primary" />
          초안 큐
          {data ? (
            <span className="ml-1 text-xs font-normal text-muted-foreground">
              {fmtNumber(data.items.length)} / 총 {fmtNumber(data.total)}건
            </span>
          ) : null}
        </CardTitle>
        <CardDescription>각 카드를 펼쳐 카테고리·질문·답변을 다듬은 뒤 승인하세요.</CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="flex flex-wrap items-center gap-1.5">
          {STATUS_TABS.map((t) => (
            <button
              key={t.value || "all"}
              type="button"
              onClick={() => setStatus(t.value)}
              className={`rounded-md px-2.5 py-1 text-xs ${
                status === t.value
                  ? "bg-primary text-primary-foreground"
                  : "border bg-background text-muted-foreground hover:bg-accent"
              }`}
            >
              {t.label}
            </button>
          ))}
          <Button
            variant="outline"
            size="sm"
            className="ml-auto"
            onClick={() => void load()}
            disabled={loading}
          >
            <RefreshCw className={`mr-1 h-3 w-3 ${loading ? "animate-spin" : ""}`} />
            새로고침
          </Button>
        </div>

        {error ? (
          <div className="rounded-md border border-destructive/50 bg-destructive/5 px-3 py-2 text-sm text-destructive">
            {error}
          </div>
        ) : loading && !data ? (
          <Spinner label="초안 불러오는 중…" />
        ) : !data || data.items.length === 0 ? (
          <p className="rounded-md border border-dashed bg-muted/30 p-6 text-center text-sm text-muted-foreground">
            해당 상태의 초안이 없습니다.
          </p>
        ) : (
          <div className="space-y-2">
            {data.items.map((d) => (
              <DraftCard key={d.draft_id} draft={d} onChanged={() => void load()} />
            ))}
          </div>
        )}
      </CardContent>
    </Card>
  );
}


function StatusBadge({ status }: { status: string }) {
  if (status === "PENDING") return <Badge variant="warning">대기</Badge>;
  if (status === "APPROVED") return <Badge variant="success">승인</Badge>;
  if (status === "REJECTED") return <Badge variant="destructive">반려</Badge>;
  return <Badge variant="muted">{status}</Badge>;
}


function DraftCard({ draft, onChanged }: { draft: FaqDraft; onChanged: () => void }) {
  const [expanded, setExpanded] = useState(draft.status_cd === "PENDING");
  const [category, setCategory] = useState(draft.category ?? "");
  const [question, setQuestion] = useState(draft.question);
  const [answer, setAnswer] = useState(draft.answer);
  const [audience, setAudience] = useState(draft.audience_cd);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState<"" | "approve" | "reject">("");
  const [err, setErr] = useState<string | null>(null);

  const editable = draft.status_cd === "PENDING";

  async function approve() {
    if (!question.trim() || !answer.trim()) {
      setErr("질문·답변을 비울 수 없습니다.");
      return;
    }
    setBusy("approve");
    setErr(null);
    try {
      await api.post(`/api/admin/faq-drafts/${draft.draft_id}/approve`, {
        category: category.trim() || null,
        question: question.trim(),
        answer: answer.trim(),
        audience_cd: audience,
      });
      onChanged();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "승인 실패");
    } finally {
      setBusy("");
    }
  }

  async function reject() {
    setBusy("reject");
    setErr(null);
    try {
      await api.post(`/api/admin/faq-drafts/${draft.draft_id}/reject`, {
        note: note.trim() || null,
      });
      onChanged();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "반려 실패");
    } finally {
      setBusy("");
    }
  }

  return (
    <div className="rounded border bg-card">
      <button
        type="button"
        onClick={() => setExpanded((v) => !v)}
        className="flex w-full items-start gap-2 p-3 text-left hover:bg-accent/40"
      >
        <div className="flex-1 min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2 text-[10px]">
            <StatusBadge status={draft.status_cd} />
            <Badge variant={draft.audience_cd === "ADMIN" ? "warning" : "primary"}>
              {draft.audience_cd === "ADMIN" ? "직원" : draft.audience_cd === "BOTH" ? "공통" : "고객"}
            </Badge>
            {draft.category ? <Badge variant="muted">{draft.category}</Badge> : null}
            {draft.approved_faq_id ? (
              <Badge variant="success">FAQ #{draft.approved_faq_id}</Badge>
            ) : null}
            <span className="ml-auto text-muted-foreground">{fmtDateTime(draft.created_at)}</span>
          </div>
          <div className="truncate text-[12px] font-medium">{draft.question}</div>
        </div>
      </button>

      {expanded ? (
        <div className="space-y-3 border-t bg-muted/20 p-3 text-[12px]">
          {/* 편집 필드 */}
          <div className="grid grid-cols-1 gap-2 md:grid-cols-[180px_140px_1fr]">
            <label className="space-y-1">
              <span className="text-[10px] font-medium text-muted-foreground">카테고리</span>
              <Input
                value={category}
                onChange={(e) => setCategory(e.target.value)}
                disabled={!editable}
                placeholder="예: 이체, 대출"
                className="h-8 text-xs"
              />
            </label>
            <label className="space-y-1">
              <span className="text-[10px] font-medium text-muted-foreground">audience</span>
              <select
                value={audience}
                onChange={(e) => setAudience(e.target.value)}
                disabled={!editable}
                className="h-8 w-full rounded-md border border-input bg-background px-2 text-xs"
              >
                <option value="USER">USER (고객)</option>
                <option value="ADMIN">ADMIN (직원)</option>
                <option value="BOTH">BOTH (공통)</option>
              </select>
            </label>
            <div className="text-[10px] text-muted-foreground self-end">
              생성: {draft.generated_by ?? "-"}
              {draft.reviewed_by ? (
                <>
                  {" · "}
                  검토자 {draft.reviewed_by}{" "}
                  {draft.reviewed_at ? <span>· {fmtDateTime(draft.reviewed_at)}</span> : null}
                </>
              ) : null}
            </div>
          </div>

          <label className="block space-y-1">
            <span className="text-[10px] font-medium text-muted-foreground">질문</span>
            <textarea
              value={question}
              onChange={(e) => setQuestion(e.target.value)}
              disabled={!editable}
              rows={2}
              className="w-full rounded-md border border-input bg-background p-2 text-xs leading-snug"
            />
          </label>

          <label className="block space-y-1">
            <span className="text-[10px] font-medium text-muted-foreground">답변</span>
            <textarea
              value={answer}
              onChange={(e) => setAnswer(e.target.value)}
              disabled={!editable}
              rows={8}
              className="w-full rounded-md border border-input bg-background p-2 text-xs leading-snug"
            />
          </label>

          {/* 근거 질문 묶음 */}
          {draft.source_questions && draft.source_questions.length > 0 ? (
            <div>
              <div className="mb-1 text-[10px] font-medium text-muted-foreground">
                근거 질문 ({draft.source_questions.length}건)
              </div>
              <ul className="list-disc space-y-0.5 pl-4 text-[11px] text-muted-foreground">
                {draft.source_questions.slice(0, 10).map((q, i) => (
                  <li key={i} className="whitespace-pre-wrap">{q}</li>
                ))}
                {draft.source_questions.length > 10 ? (
                  <li className="list-none text-muted-foreground/70">
                    … 외 {draft.source_questions.length - 10}건
                  </li>
                ) : null}
              </ul>
            </div>
          ) : null}

          {/* 반려 사유 표시 (REJECTED) */}
          {draft.status_cd === "REJECTED" && draft.review_note ? (
            <div className="rounded border border-destructive/40 bg-destructive/5 px-2 py-1.5 text-[11px] text-destructive">
              반려 사유: {draft.review_note}
            </div>
          ) : null}

          {/* 액션 — PENDING 만 */}
          {editable ? (
            <div className="space-y-2 border-t pt-3">
              <label className="block space-y-1">
                <span className="text-[10px] font-medium text-muted-foreground">반려 사유 (선택)</span>
                <Input
                  value={note}
                  onChange={(e) => setNote(e.target.value)}
                  placeholder="반려 시 사유 — 승인엔 사용 안 함"
                  className="h-8 text-xs"
                />
              </label>
              {err ? (
                <div className="rounded border border-destructive/40 bg-destructive/5 px-2 py-1 text-[11px] text-destructive">
                  {err}
                </div>
              ) : null}
              <div className="flex justify-end gap-2">
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => void reject()}
                  disabled={busy !== ""}
                >
                  {busy === "reject" ? (
                    <Loader2 className="mr-1 h-3 w-3 animate-spin" />
                  ) : (
                    <X className="mr-1 h-3 w-3" />
                  )}
                  반려
                </Button>
                <Button size="sm" onClick={() => void approve()} disabled={busy !== ""}>
                  {busy === "approve" ? (
                    <Loader2 className="mr-1 h-3 w-3 animate-spin" />
                  ) : (
                    <Check className="mr-1 h-3 w-3" />
                  )}
                  승인 → AI_FAQ 반영
                </Button>
              </div>
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
