"""RAG 골든셋 baseline 측정 — 검색(Retrieval) 품질 + 거절/가드 경로 채점.

실행:
    docker compose exec backend python -m app.scripts.eval_rag

읽기: /app/data/rag-golden.jsonl  (gold_ref 안정 참조)
대상: public.AI_FAQ (chat_send 와 동일한 pgvector top-5 검색 재현)

채점:
  - FAQ/TERMS/SOP 행 → Hit@5 (정답 문서가 top-5 안?) + MRR (정답 순위 역수)
  - REFUSE 행        → top1 거리 > 0.70 이면 "거절했을 것" = 성공
  - GUARD 행         → 실제 가드 함수(authz/multi_topic/profanity) 발동 여부

gold_ref 해석 (TRUNCATE 로 ID 가 밀려도 안전하게 내용 매칭):
  - "FAQ:Q8"             → AI_FAQ.QUESTION == seed-faq Q8 질문 (CATEGORY != TERMS)
  - "TERMS:03-time-..."  → CATEGORY='TERMS' AND QUESTION startswith "<파일 H1 제목> · "
  - "SOP_CAT:AML"        → SOURCE_TAG='SYNTH_SOP' AND CATEGORY='AML'
"""

from __future__ import annotations

import asyncio
import collections
import json
import os
import re
from pathlib import Path

# TERMS QUESTION 구분자 — 기본약관은 " · ", 상품 특약약관은 " — " 두 형식 혼재
_TERMS_SEP = re.compile(r"\s[·—]\s")

import asyncpg

from app.service import chatbot as cb
from app.service.chatbot import _embed_query, _parse_faq
from app.service.chatbot_authz_guard import detect_authz_violation
from app.service.chatbot_multi_topic import detect_multi_topic
from app.service.chatbot_offscope_guard import detect_offscope

DATA = Path(os.getenv("RAG_DATA_DIR", "/app/data"))
GOLD = DATA / "rag-golden.jsonl"
REFUSE_DIST = 0.70  # chat_send 의 매칭 부적합 거절 임계치


def load_gold() -> list[dict]:
    out = []
    for line in GOLD.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def faq_qmap() -> dict[int, str]:
    return {e["faq_id"]: e["question"] for e in _parse_faq(DATA / "seed-faq.md")}


def terms_titlemap() -> dict[str, str]:
    m: dict[str, str] = {}
    d = DATA / "seed-terms"
    for p in sorted(d.glob("*.md")):
        if p.name.lower().startswith("readme"):
            continue
        title = p.stem
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.startswith("# ") and not line.startswith("## "):
                title = line.lstrip("# ").strip() or title
                break
        m[p.stem] = title
    return m


def _aud_filter(audience: str) -> list[str]:
    return ["USER", "BOTH"] if audience != "ADMIN" else ["USER", "ADMIN", "BOTH"]


async def retrieve(conn, qvec: str, audience: str, limit: int = 5):
    return await conn.fetch(
        'SELECT "FAQ_ID","CATEGORY","QUESTION","AUDIENCE_CD","SOURCE_TAG", '
        '("EMBEDDING" <=> $1::vector) - '
        "(CASE WHEN \"SOURCE_TAG\"='SYNTH_SOP' THEN 0.15 ELSE 0.0 END) AS distance "
        'FROM public."AI_FAQ" '
        "WHERE \"STATUS_CD\"='ACTIVE' AND (\"DELETE_YN\" IS NULL OR \"DELETE_YN\"='N') "
        'AND "AUDIENCE_CD" = ANY($2::text[]) '
        f"ORDER BY distance LIMIT {int(limit)}",
        qvec, _aud_filter(audience),
    )


def row_matches(row, gold_ref: list[str], qmap: dict[int, str], tmap: dict[str, str]) -> bool:
    q = row["QUESTION"] or ""
    cat = row["CATEGORY"] or ""
    src = row["SOURCE_TAG"] or ""
    for g in gold_ref:
        kind, _, val = g.partition(":")
        if kind == "FAQ":
            qn = int(val.lstrip("Q"))
            if cat != "TERMS" and src != "SYNTH_SOP" and q == qmap.get(qn):
                return True
        elif kind == "TERMS":
            title = tmap.get(val)
            if cat == "TERMS" and title:
                head = _TERMS_SEP.split(q, maxsplit=1)[0].strip()
                if head == title:
                    return True
        elif kind == "SOP_CAT":
            if src == "SYNTH_SOP" and cat == val:
                return True
    return False


def guard_fires(q: str, audience: str, guard_type: str) -> bool:
    if guard_type == "AUTHZ":
        return detect_authz_violation(q, audience) is not None
    if guard_type == "MULTI_TOPIC":
        return bool(detect_multi_topic(q))
    if guard_type == "PROFANITY":
        return bool(cb._PROFANITY.search(q))
    return False


async def main() -> None:
    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        raise SystemExit("DATABASE_URL 필요")
    gold = load_gold()
    qmap, tmap = faq_qmap(), terms_titlemap()

    conn = await asyncpg.connect(dsn)
    try:
        total = await conn.fetchval('SELECT COUNT(*) FROM public."AI_FAQ"')
        n_terms = await conn.fetchval("SELECT COUNT(*) FROM public.\"AI_FAQ\" WHERE \"CATEGORY\"='TERMS'")
        n_sop = await conn.fetchval("SELECT COUNT(*) FROM public.\"AI_FAQ\" WHERE \"SOURCE_TAG\"='SYNTH_SOP'")
        print(f"AI_FAQ 총 {total} (TERMS {n_terms} / SYNTH_SOP {n_sop} / FAQ {total - n_terms - n_sop})")
        print(f"골든셋 {len(gold)}개 측정 시작\n")

        # 집계 버킷
        retr = [r for r in gold if r["expected_tier"] in ("KEYWORD", "FAQ", "VECTOR")]
        refuse = [r for r in gold if r["expected_tier"] == "REFUSE"]
        guard = [r for r in gold if r["expected_tier"] == "GUARD"]

        hits = 0
        rr_sum = 0.0
        by_cat = collections.defaultdict(lambda: [0, 0])  # cat -> [hit, total]
        by_diff = collections.defaultdict(lambda: [0, 0])
        misses = []
        legit_top1s = []  # 정상(답 있는) 질문의 top1 거리 — 거절 임계값 sweep 용
        offscope_fp = []  # off-scope 가드가 정상 질문에 잘못 발동한 경우(위양성)
        for r in retr:
            qvec = _embed_query(r["q"])
            rows = await retrieve(conn, qvec, r["audience"])
            if rows:
                legit_top1s.append(float(rows[0]["distance"]))
            if detect_offscope(r["q"], r["audience"]) is not None:
                offscope_fp.append((r["id"], r["q"][:30]))
            rank = 0
            for i, row in enumerate(rows, 1):
                if row_matches(row, r["gold_ref"], qmap, tmap):
                    rank = i
                    break
            hit = rank > 0
            hits += hit
            rr_sum += (1.0 / rank) if rank else 0.0
            by_cat[r["category"]][0] += hit
            by_cat[r["category"]][1] += 1
            by_diff[r["difficulty"]][0] += hit
            by_diff[r["difficulty"]][1] += 1
            if not hit:
                top = rows[0] if rows else None
                misses.append((r["id"], r["q"][:30], r["gold_ref"],
                               f'{(top["QUESTION"] or "")[:30]}@{float(top["distance"]):.2f}' if top else "-"))

        # 거절 채점 — 거리만 vs (거리 + off-scope 가드)
        ref_dist_only = 0
        ref_combined = 0
        refuse_top1s = []  # OOD 질문의 top1 거리 — sweep 용
        for r in refuse:
            qvec = _embed_query(r["q"])
            rows = await retrieve(conn, qvec, r["audience"])
            top_d = float(rows[0]["distance"]) if rows else 999.0
            refuse_top1s.append((r["id"], r["q"][:24], top_d))
            by_dist = top_d > REFUSE_DIST
            by_guard = detect_offscope(r["q"], r["audience"]) is not None
            ref_dist_only += by_dist
            ref_combined += by_dist or by_guard

        # 가드 채점
        g_ok = 0
        for r in guard:
            g_ok += guard_fires(r["q"], r["audience"], r.get("guard_type", ""))

        n = len(retr)
        print("=" * 56)
        print(f"[검색] Hit@5 = {hits}/{n} = {hits/n:.3f}    MRR = {rr_sum/n:.3f}")
        print("-" * 56)
        print("카테고리별 Hit@5:")
        for c in sorted(by_cat):
            h, t = by_cat[c]
            print(f"  {c:14s} {h:2d}/{t:2d}  {h/t:.2f}")
        print("난이도별 Hit@5:")
        for d in ("easy", "medium", "hard"):
            if d in by_diff:
                h, t = by_diff[d]
                print(f"  {d:14s} {h:2d}/{t:2d}  {h/t:.2f}")
        print("-" * 56)
        print(f"[거절] 거리만(>{REFUSE_DIST})       = {ref_dist_only}/{len(refuse)}")
        print(f"[거절] +off-scope 가드        = {ref_combined}/{len(refuse)}")
        print(f"       off-scope 정상 오발동  = {len(offscope_fp)}/{len(retr)}"
              + (f"  {offscope_fp}" if offscope_fp else ""))
        print(f"[가드] authz/multi/profanity  = {g_ok}/{len(guard)}")
        print("=" * 56)
        if misses:
            print(f"\n검색 실패 {len(misses)}건 (id | 질문 | 정답ref | top1@거리):")
            for m in misses:
                print(f"  {m[0]} | {m[1]} | {m[2]} | {m[3]}")

        # ---- 거절 임계값 sweep ----
        print("\n" + "=" * 56)
        print("거절 임계값(REFUSE_DIST) sweep")
        print("OOD top1 거리 (이 값보다 임계값 낮으면 거절됨):")
        for rid, q, d in sorted(refuse_top1s, key=lambda x: x[2]):
            print(f"  {rid} | {q:24s} | {d:.3f}")
        print("-" * 56)
        n_legit = len(legit_top1s)
        n_ood = len(refuse_top1s)
        print(f"{'임계값':>6} | {'OOD거절':>8} | {'정상오거절':>10} | net")
        best = None
        for i in range(50, 81, 2):
            t = i / 100.0
            rc = sum(1 for _, _, d in refuse_top1s if d > t)       # OOD 올바르게 거절
            fr = sum(1 for d in legit_top1s if d > t)              # 정상인데 잘못 거절
            net = rc / n_ood - fr / n_legit
            mark = ""
            # 정상 오거절 0 유지하면서 OOD 거절 최대인 지점 추천
            if fr == 0 and (best is None or rc > best[1]):
                best = (t, rc)
            print(f"{t:6.2f} | {rc:3d}/{n_ood:<4d} | {fr:4d}/{n_legit:<5d} | {net:+.3f}{mark}")
        if best:
            print(f"\n추천 임계값 = {best[0]:.2f} "
                  f"(정상 오거절 0 유지하며 OOD {best[1]}/{n_ood} 거절). 현재값 0.70 과 비교.")

        # ---- 쿼리 재작성 비교 (REWRITE_EVAL=1 일 때만, LLM 호출로 느림) ----
        if os.getenv("REWRITE_EVAL"):
            from app.service.chatbot_query_rewrite import (
                llm_rewrite_query, normalize_query,
            )

            async def _ident(q):
                return q

            async def _rule(q):
                return normalize_query(q)

            async def _score(transform):
                hit_ids = set()
                rr = 0.0
                for r in retr:
                    q = await transform(r["q"])
                    rows = await retrieve(conn, _embed_query(q), r["audience"])
                    for i, row in enumerate(rows, 1):
                        if row_matches(row, r["gold_ref"], qmap, tmap):
                            hit_ids.add(r["id"])
                            rr += 1.0 / i
                            break
                return hit_ids, rr

            nn = len(retr)
            print("\n" + "=" * 56)
            print(f"쿼리 재작성 비교 (검색 {nn}건)")
            raw_set, raw_rr = await _score(_ident)
            rule_set, rule_rr = await _score(_rule)
            llm_set, llm_rr = await _score(llm_rewrite_query)
            print(f"{'방식':<6} | {'Hit@5':>10} | {'MRR':>6}")
            print(f"{'raw':<6} | {len(raw_set):>3}/{nn:<3} {len(raw_set)/nn:.3f} | {raw_rr/nn:.3f}")
            print(f"{'rule':<6} | {len(rule_set):>3}/{nn:<3} {len(rule_set)/nn:.3f} | {rule_rr/nn:.3f}")
            print(f"{'llm':<6} | {len(llm_set):>3}/{nn:<3} {len(llm_set)/nn:.3f} | {llm_rr/nn:.3f}")
            print(f"rule 회복: {sorted(rule_set - raw_set)}  rule 깨짐: {sorted(raw_set - rule_set)}")
            print(f"llm  회복: {sorted(llm_set - raw_set)}  llm  깨짐: {sorted(raw_set - llm_set)}")
            # 미스였던 질문들의 LLM 재작성 예시
            print("재작성 예시(원문 → LLM):")
            for r in retr:
                if r["id"] in (raw_set):
                    continue
                rw = await llm_rewrite_query(r["q"])
                print(f"  {r['id']}: {r['q'][:30]}  →  {rw[:40]}")

        # ---- 하이브리드 RRF offline 측정 (HYBRID_EVAL=1) ----
        if os.getenv("HYBRID_EVAL"):
            from app.service.chatbot import _tokenize
            from app.service.chatbot_query_rewrite import normalize_query

            print("\n" + "=" * 56)
            print("하이브리드 RRF (벡터 top20 + sparse top20 → RRF top5)")
            allrows = await conn.fetch(
                'SELECT "FAQ_ID","CATEGORY","QUESTION","ANSWER","AUDIENCE_CD","SOURCE_TAG" '
                'FROM public."AI_FAQ" WHERE "STATUS_CD"=\'ACTIVE\' '
                "AND (\"DELETE_YN\" IS NULL OR \"DELETE_YN\"='N')"
            )
            docs = {}
            for rr_ in allrows:
                txt = (rr_["QUESTION"] or "") + " " + (rr_["ANSWER"] or "")[:1000]
                docs[int(rr_["FAQ_ID"])] = {
                    "CATEGORY": rr_["CATEGORY"], "QUESTION": rr_["QUESTION"],
                    "SOURCE_TAG": rr_["SOURCE_TAG"], "AUD": rr_["AUDIENCE_CD"],
                    "tok": _tokenize(txt), "low": txt.lower(),
                }
            print(f"  코퍼스 {len(docs)} 토큰화 완료")

            def sparse_rank(query, audience, mode, nn=20):
                qtok = _tokenize(query)
                allow = set(_aud_filter(audience))
                scored = []
                for fid, d in docs.items():
                    if d["AUD"] not in allow:
                        continue
                    if mode == "overlap":
                        s = len(qtok & d["tok"])
                    else:  # substr: 쿼리 토큰이 문서 본문에 부분문자열로 포함
                        s = sum(1 for t in qtok if len(t) >= 2 and t in d["low"])
                    if s > 0:
                        scored.append((s, fid))
                scored.sort(key=lambda x: -x[0])
                return [fid for _, fid in scored[:nn]]

            def rrf(dense_ids, sparse_ids, k=60):
                sc = collections.defaultdict(float)
                for rk, fid in enumerate(dense_ids, 1):
                    sc[fid] += 1.0 / (k + rk)
                for rk, fid in enumerate(sparse_ids, 1):
                    sc[fid] += 1.0 / (k + rk)
                return [fid for fid, _ in sorted(sc.items(), key=lambda x: -x[1])[:5]]

            async def run(mode):
                hit = set()
                for r in retr:
                    qn = normalize_query(r["q"])
                    drows = await retrieve(conn, _embed_query(qn), r["audience"], limit=20)
                    dids = [int(x["FAQ_ID"]) for x in drows]
                    fused = rrf(dids, sparse_rank(qn, r["audience"], mode))
                    for fid in fused:
                        if fid in docs and row_matches(docs[fid], r["gold_ref"], qmap, tmap):
                            hit.add(r["id"])
                            break
                return hit

            base = set()
            for r in retr:
                qn = normalize_query(r["q"])
                rows = await retrieve(conn, _embed_query(qn), r["audience"], limit=5)
                for row in rows:
                    if row_matches(row, r["gold_ref"], qmap, tmap):
                        base.add(r["id"])
                        break
            ov = await run("overlap")
            sub = await run("substr")
            nn = len(retr)
            print(f"  벡터only(정규화)   Hit@5 = {len(base)}/{nn} {len(base)/nn:.3f}")
            print(f"  +sparse overlap    Hit@5 = {len(ov)}/{nn} {len(ov)/nn:.3f}  회복={sorted(ov - base)} 깨짐={sorted(base - ov)}")
            print(f"  +sparse substr     Hit@5 = {len(sub)}/{nn} {len(sub)/nn:.3f}  회복={sorted(sub - base)} 깨짐={sorted(base - sub)}")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
