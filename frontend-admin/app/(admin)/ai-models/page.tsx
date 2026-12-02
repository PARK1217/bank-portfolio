"use client";

// AI 모델 설정 — /api/admin/ai-settings
// 작업 종류별(일반 답변·빠른 응답) 1·2순위 모델과, 챗봇 「답변 모델」 칩에 보여 줄 모델을 고른다.
// 고르면 짧은 시험 호출로 키·크레딧·모델 이름을 확인하고(10분 기억), 확인된 모델만 저장된다.
// 저장은 AI_SETTINGS_ADMINS 에 있는 사번만 — 공개 데모 관리자 계정은 보기만 된다. 저장하면 다음 요청부터 바로 적용(재시작 없음).

import { useCallback, useEffect, useMemo, useState } from "react";
import { Check, Cpu, KeyRound, Loader2, RefreshCw, RotateCcw, Save, X } from "lucide-react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Spinner } from "@/components/ui/spinner";
import { Table, TBody, TD, TH, THead, TR } from "@/components/ui/table";
import {
  api,
  ApiError,
  type AiSettingsResponse,
  type ChainLevel,
  type ModelCheck,
  type ModelRef,
} from "@/lib/api";
import { fmtDateTime } from "@/lib/utils";
import { fmtUsd } from "@/lib/money";

const LEVEL_DESC: Record<ChainLevel, string> = {
  balanced: "약관·FAQ 상담 답변 · FAQ 초안",
  fast: "안내(애매한 질문 분류) · 이상거래 설명 · 답변 평가",
};

type Slot = ModelRef | null;
type Draft = Record<ChainLevel, [Slot, Slot]>;
type CheckState = ModelCheck | "loading";

const keyOf = (r: ModelRef) => `${r.provider}|${r.model}`;
const same = (a: Slot, b: Slot) => (a && b ? a.provider === b.provider && a.model === b.model : a === b);
const PROVIDER_LABEL: Record<string, string> = { openai: "OpenAI", anthropic: "Anthropic" };
const nameOf = (r: ModelRef) => `${PROVIDER_LABEL[r.provider] ?? r.provider} ${r.model}`;

function draftFrom(d: AiSettingsResponse): Draft {
  const out = {} as Draft;
  for (const l of d.levels) {
    const src: ModelRef[] = l.saved ?? l.effective.map(({ provider, model }) => ({ provider, model }));
    out[l.level] = [src[0] ?? null, src[1] ?? null];
  }
  return out;
}

function CheckBadge({ st }: { st: CheckState | undefined }) {
  if (!st) return <Badge variant="muted">확인 전</Badge>;
  if (st === "loading")
    return (
      <Badge variant="muted">
        <Loader2 className="mr-1 h-3 w-3 animate-spin" />
        확인 중
      </Badge>
    );
  return (
    <Badge variant={st.ok ? "success" : st.kind === "no_key" ? "muted" : "destructive"} title={st.detail ?? undefined}>
      {st.ok ? <Check className="mr-1 h-3 w-3" /> : <X className="mr-1 h-3 w-3" />}
      {st.reason}
      {st.ok && st.latency_ms ? ` · ${(st.latency_ms / 1000).toFixed(1)}초` : ""}
    </Badge>
  );
}

export default function AiModelsPage() {
  const [data, setData] = useState<AiSettingsResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [edited, setEdited] = useState<Draft | null>(null);
  const [userEdited, setUserEdited] = useState<ModelRef[] | null>(null);
  const [fresh, setFresh] = useState<Record<string, CheckState>>({});
  const [saving, setSaving] = useState(false);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setData(await api.get<AiSettingsResponse>("/api/admin/ai-settings"));
      setEdited(null);
      setUserEdited(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "AI 모델 설정을 불러오지 못했습니다.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  // 서버가 기억하는 시험 결과 + 이 화면에서 새로 확인한 결과
  const checks = useMemo(() => {
    const m: Record<string, CheckState> = {};
    data?.catalog.forEach((c) => c.check && (m[keyOf(c)] = c.check));
    data?.levels.forEach((l) => l.effective.forEach((e) => e.check && (m[keyOf(e)] = e.check)));
    return { ...m, ...fresh };
  }, [data, fresh]);

  const base = useMemo(() => (data ? draftFrom(data) : null), [data]);
  const draft = edited ?? base;
  const userBase = useMemo(() => data?.user_models.map(({ provider, model }) => ({ provider, model })) ?? [], [data]);
  const userDraft = userEdited ?? userBase;
  const canSave = Boolean(data?.can_save);

  async function runCheck(ref: ModelRef, force = false) {
    const k = keyOf(ref);
    setFresh((c) => ({ ...c, [k]: "loading" }));
    try {
      const r = await api.post<ModelCheck>("/api/admin/ai-settings/check", { ...ref, force });
      setFresh((c) => ({ ...c, [k]: r }));
    } catch (e) {
      const reason = e instanceof ApiError ? e.message : "확인하지 못했어요";
      setFresh((c) => ({ ...c, [k]: { ...ref, ok: false, kind: "error", reason, checked_at: new Date().toISOString() } }));
    }
  }

  function needCheck(ref: ModelRef) {
    const st = checks[keyOf(ref)];
    if (canSave && (!st || (st !== "loading" && !st.ok))) void runCheck(ref, Boolean(st));
  }

  function setSlot(level: ChainLevel, idx: 0 | 1, ref: Slot) {
    if (!draft) return;
    setMsg(null);
    const pair = [...draft[level]] as [Slot, Slot];
    pair[idx] = ref;
    if (idx === 0 && ref && same(ref, pair[1])) pair[1] = null; // 1·2순위가 같으면 2순위 비움
    setEdited({ ...draft, [level]: pair });
    if (ref) needCheck(ref);
  }

  function toggleUserModel(ref: ModelRef) {
    setMsg(null);
    const has = userDraft.some((m) => same(m, ref));
    setUserEdited(has ? userDraft.filter((m) => !same(m, ref)) : [...userDraft, ref]);
    if (!has) needCheck(ref);
  }

  const isOk = (r: ModelRef) => {
    const st = checks[keyOf(r)];
    return Boolean(st && st !== "loading" && st.ok);
  };
  const chainChanged = Boolean(
    draft && base && (Object.keys(draft) as ChainLevel[]).some((l) => !same(draft[l][0], base[l][0]) || !same(draft[l][1], base[l][1])),
  );
  const chainReady = Boolean(draft && (Object.keys(draft) as ChainLevel[]).every((l) => draft[l][0] && draft[l].every((s) => !s || isOk(s))));
  const userChanged =
    userDraft.length !== userBase.length || userDraft.some((m) => !userBase.some((b) => same(b, m)));
  const userReady = userDraft.every(isOk);

  async function saveChains(reset = false) {
    if (!draft || saving) return;
    const text = reset
      ? "작업 종류별 모델 순서를 기본(Anthropic claude-haiku-5-5 → OpenAI gpt-6-luna)으로 되돌릴까요?"
      : `AI 모델 순서를 이렇게 바꿀까요?\n\n${(Object.keys(draft) as ChainLevel[])
          .map((l) => `${data?.levels.find((x) => x.level === l)?.label}: ${draft[l].filter(Boolean).map((s) => nameOf(s!)).join(" → ")}`)
          .join("\n")}\n\n다음 요청부터 바로 적용돼요.`;
    if (!confirm(text)) return;
    setSaving(true);
    try {
      const chains = reset ? null : Object.fromEntries((Object.keys(draft) as ChainLevel[]).map((l) => [l, draft[l].filter(Boolean)]));
      await api.put("/api/admin/ai-settings/chains", { chains });
      await load();
      setMsg({ ok: true, text: reset ? "기본 순서로 되돌렸어요." : "저장했어요. 다음 요청부터 적용됩니다." });
    } catch (e) {
      setMsg({ ok: false, text: e instanceof Error ? e.message : "저장하지 못했어요" });
    } finally {
      setSaving(false);
    }
  }

  async function saveUserModels() {
    if (saving) return;
    if (!confirm(`챗봇 「답변 모델」 칩에 이 모델을 보여 줄까요?\n\n${userDraft.map(nameOf).join("\n") || "(없음 — 칩을 숨김)"}`)) return;
    setSaving(true);
    try {
      await api.put("/api/admin/ai-settings/user-models", { models: userDraft });
      await load();
      setMsg({ ok: true, text: "사용자에게 보여 줄 모델을 저장했어요." });
    } catch (e) {
      setMsg({ ok: false, text: e instanceof Error ? e.message : "저장하지 못했어요" });
    } finally {
      setSaving(false);
    }
  }

  const options = data?.catalog ?? [];

  return (
    <div className="space-y-4">
      <div className="flex items-end justify-between">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight flex items-center gap-2">
            <Cpu className="h-5 w-5 text-primary" />
            AI 모델
          </h1>
          <p className="text-sm text-muted-foreground">
            작업 종류별 1·2순위 모델과 챗봇에서 고를 수 있는 모델. 고르면 짧은 시험 호출로 쓸 수 있는지 확인하고, 확인된 모델만 저장됩니다.
          </p>
        </div>
        <Button variant="outline" size="sm" onClick={() => void load()} disabled={loading}>
          <RefreshCw className={`mr-1 h-3 w-3 ${loading ? "animate-spin" : ""}`} />
          새로고침
        </Button>
      </div>

      {error && <div className="rounded-md bg-destructive/10 p-3 text-sm text-destructive">{error}</div>}
      {!data && loading && <Spinner />}

      {data && (
        <>
          <Card>
            <CardContent className="flex flex-wrap items-center gap-3 p-4 text-sm">
              <KeyRound className="h-4 w-4 text-muted-foreground" />
              {data.providers.map((p) => (
                <span key={p.provider} className="flex items-center gap-1">
                  {p.label}
                  <Badge variant={p.has_key ? "success" : "muted"}>{p.has_key ? "키 있음" : "키 없음"}</Badge>
                </span>
              ))}
              <span className="text-xs text-muted-foreground">키 값은 서버 .env 에만 있고 화면·응답에는 나오지 않습니다.</span>
              <span className="ml-auto text-xs text-muted-foreground">
                {data.updated_at ? `마지막 저장 ${fmtDateTime(data.updated_at)} · ${data.updated_by ?? "-"}` : "저장한 설정 없음(기본 순서)"}
              </span>
            </CardContent>
          </Card>

          {!data.table_ready && (
            <div className="rounded-md bg-warning/10 p-3 text-xs text-warning">
              설정 테이블(AI_APP_SETTING)이 없습니다. db/31_ai_settings.sql 을 적용해야 저장할 수 있어요. 지금은 기본 순서로 동작합니다.
            </div>
          )}
          {!data.can_save && data.save_blocked_reason && (
            <div className="rounded-md bg-muted p-3 text-xs text-muted-foreground">{data.save_blocked_reason}</div>
          )}
          {msg && (
            <div className={`rounded-md p-3 text-xs ${msg.ok ? "bg-success/10 text-success" : "bg-destructive/10 text-destructive"}`}>{msg.text}</div>
          )}

          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="text-base">작업 종류별 순서</CardTitle>
              <CardDescription className="text-xs">
                1순위가 실패하면 2순위, 그다음 키가 있는 기본 모델 순서로 넘어갑니다. 저장하지 않으면 기본(Anthropic claude-haiku-5-5 → OpenAI gpt-6-luna)을 씁니다.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              {draft &&
                data.levels.map((lv) => (
                  <div key={lv.level} className="rounded-md border p-3">
                    <div className="flex flex-wrap items-baseline gap-2">
                      <span className="font-medium">{lv.label}</span>
                      <span className="text-xs text-muted-foreground">{LEVEL_DESC[lv.level]}</span>
                      {lv.saved ? <Badge variant="primary">저장한 순서</Badge> : <Badge variant="muted">기본</Badge>}
                    </div>
                    <div className="mt-2 grid gap-2 sm:grid-cols-2">
                      {([0, 1] as const).map((idx) => {
                        const cur = draft[lv.level][idx];
                        return (
                          <div key={idx} className="space-y-1">
                            <div className="text-[11px] text-muted-foreground">{idx === 0 ? "1순위" : "2순위(선택)"}</div>
                            <select
                              className="h-9 w-full rounded-md border bg-background px-2 text-sm"
                              disabled={!canSave}
                              value={cur ? keyOf(cur) : ""}
                              onChange={(e) => {
                                const v = e.target.value;
                                const ref = options.find((o) => keyOf(o) === v);
                                setSlot(lv.level, idx, ref ? { provider: ref.provider, model: ref.model } : null);
                              }}
                            >
                              {idx === 1 && <option value="">(없음)</option>}
                              {options.map((o) => (
                                <option key={keyOf(o)} value={keyOf(o)}>
                                  {o.label} — 입력 {fmtUsd(o.input_per_1m_usd)}/100만
                                </option>
                              ))}
                            </select>
                            {cur && <CheckBadge st={checks[keyOf(cur)]} />}
                          </div>
                        );
                      })}
                    </div>
                  </div>
                ))}
              <div className="flex flex-wrap gap-2">
                <Button size="sm" disabled={!canSave || !chainChanged || !chainReady || saving} onClick={() => void saveChains()}>
                  <Save className="mr-1 h-3 w-3" />
                  순서 저장
                </Button>
                <Button size="sm" variant="outline" disabled={!canSave || saving} onClick={() => void saveChains(true)}>
                  <RotateCcw className="mr-1 h-3 w-3" />
                  기본으로
                </Button>
                {chainChanged && !chainReady && <span className="text-xs text-muted-foreground">확인된 모델만 저장할 수 있어요</span>}
              </div>
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="text-base">사용자에게 보여 줄 모델 (「답변 모델: 자동 ▾」 칩)</CardTitle>
              <CardDescription className="text-xs">
                고객 챗봇에는 입력 단가 $0.5/100만 토큰 이하 모델만 보입니다(공개 데모 비용 보호). 관리자 AI 업무 도우미에는 고른 모델 전부가 실제 이름으로 보입니다.
                사용자가 모델을 고르면 그 모델 하나만 시도하고, 실패하면 「다른 모델로 다시 물어보기」 버튼이 나옵니다.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-3">
              <Table>
                <THead>
                  <TR>
                    <TH className="w-10">보임</TH>
                    <TH>모델</TH>
                    <TH>고객 화면 이름</TH>
                    <TH className="text-right">입력/출력 단가(100만 토큰)</TH>
                    <TH>시험 결과</TH>
                    <TH />
                  </TR>
                </THead>
                <TBody>
                  {options.map((o) => {
                    const ref = { provider: o.provider, model: o.model };
                    const on = userDraft.some((m) => same(m, ref));
                    const st = checks[keyOf(ref)];
                    return (
                      <TR key={keyOf(o)}>
                        <TD>
                          <input type="checkbox" checked={on} disabled={!canSave} onChange={() => toggleUserModel(ref)} />
                        </TD>
                        <TD className="text-xs">
                          {o.label}
                          {o.status ? <span className="ml-1 text-muted-foreground">({o.status})</span> : null}
                        </TD>
                        <TD className="text-xs">
                          {o.demo_allowed ? `${o.user_label ?? ""} · ${o.model}` : <span className="text-muted-foreground">고객 화면에 안 보임(관리자만)</span>}
                        </TD>
                        <TD className="text-right text-xs tabular-nums">
                          {fmtUsd(o.input_per_1m_usd)} / {fmtUsd(o.output_per_1m_usd)}
                        </TD>
                        <TD>
                          <CheckBadge st={st} />
                        </TD>
                        <TD>
                          <Button size="sm" variant="ghost" disabled={!canSave || st === "loading"} onClick={() => void runCheck(ref, true)}>
                            다시 확인
                          </Button>
                        </TD>
                      </TR>
                    );
                  })}
                </TBody>
              </Table>
              <div className="flex flex-wrap items-center gap-2">
                <Button size="sm" disabled={!canSave || !userChanged || !userReady || saving} onClick={() => void saveUserModels()}>
                  <Save className="mr-1 h-3 w-3" />
                  보여 줄 모델 저장
                </Button>
                {userChanged && !userReady && <span className="text-xs text-muted-foreground">확인된 모델만 저장할 수 있어요</span>}
                <span className="ml-auto text-xs text-muted-foreground">
                  오늘 AI 사용 {fmtUsd(data.budget.spent_usd)}
                  {data.budget.limit_usd !== null ? ` / 상한 ${fmtUsd(data.budget.limit_usd)}` : " (상한 없음)"}
                  {data.budget.reached ? " — 상한 도달" : ""}
                </span>
              </div>
            </CardContent>
          </Card>
        </>
      )}
    </div>
  );
}
