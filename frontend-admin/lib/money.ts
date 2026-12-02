// AI 비용 표시 — 저장은 달러, 원화는 ECOS 환율(기준일 함께 표시)로 화면에서 계산.

export const PRICE_UNKNOWN = "단가 없음";

/** $0.000123 처럼 작은 금액도 0 으로 뭉개지지 않게 자릿수를 남긴다. */
export function fmtUsd(v: number | null | undefined): string {
  if (v === null || v === undefined) return PRICE_UNKNOWN;
  if (v === 0) return "$0";
  const abs = Math.abs(v);
  const digits = abs >= 1 ? 2 : abs >= 0.01 ? 4 : 6;
  return "$" + v.toLocaleString("en-US", { minimumFractionDigits: 0, maximumFractionDigits: digits });
}

export function fmtKrw(usd: number | null | undefined, rate: number | null | undefined): string | null {
  if (usd === null || usd === undefined || !rate) return null;
  const krw = usd * rate;
  return krw.toLocaleString("ko-KR", { maximumFractionDigits: krw >= 10 ? 0 : 2 }) + "원";
}

/** "20261201" → "2026-12-01" */
export function fmtRateDate(d: string | null | undefined): string {
  if (!d || d.length !== 8) return d ?? "";
  return `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)}`;
}
