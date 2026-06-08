# -*- coding: utf-8 -*-
"""Tx / RAG 설명용 손그림 참고 다이어그램 생성기.
matplotlib 으로 docs/img/*.png 3장 출력. 한글=맑은 고딕.
재생성: python docs/_gen_diagrams.py
"""
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, FancyArrowPatch

plt.rcParams["font.family"] = "Malgun Gothic"
plt.rcParams["axes.unicode_minus"] = False

OUT = __file__.rsplit("/", 1)[0].rsplit("\\", 1)[0] + "/img"
import os
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "img")

# 색
C_BLUE = "#dbeafe"; E_BLUE = "#2563eb"
C_GREEN = "#dcfce7"; E_GREEN = "#16a34a"
C_AMBER = "#fef3c7"; E_AMBER = "#d97706"
C_RED = "#fee2e2"; E_RED = "#dc2626"
C_GRAY = "#f1f5f9"; E_GRAY = "#64748b"
C_PURP = "#ede9fe"; E_PURP = "#7c3aed"


def box(ax, x, y, w, h, text, fc=C_BLUE, ec=E_BLUE, fs=11, bold=False, ls="-", tc="#0f172a"):
    p = FancyBboxPatch((x - w / 2, y - h / 2), w, h,
                       boxstyle="round,pad=0.3,rounding_size=1.2",
                       linewidth=1.8, edgecolor=ec, facecolor=fc, linestyle=ls, zorder=2)
    ax.add_patch(p)
    ax.text(x, y, text, ha="center", va="center", fontsize=fs,
            fontweight="bold" if bold else "normal", color=tc, zorder=3, linespacing=1.35)


def arrow(ax, x1, y1, x2, y2, label=None, ec=E_GRAY, fs=9.5, rad=0.0, lx=None, ly=None):
    a = FancyArrowPatch((x1, y1), (x2, y2),
                        arrowstyle="-|>", mutation_scale=16, linewidth=1.6,
                        color=ec, connectionstyle=f"arc3,rad={rad}", zorder=1)
    ax.add_patch(a)
    if label:
        mx = lx if lx is not None else (x1 + x2) / 2
        my = ly if ly is not None else (y1 + y2) / 2
        ax.text(mx, my, label, ha="center", va="center", fontsize=fs, color="#475569",
                bbox=dict(boxstyle="round,pad=0.2", fc="white", ec="none"), zorder=4)


def new_ax(w, h, title):
    fig, ax = plt.subplots(figsize=(w, h))
    ax.set_xlim(0, 100); ax.set_ylim(0, 100); ax.axis("off")
    ax.text(50, 98, title, ha="center", va="top", fontsize=16, fontweight="bold", color="#0f172a")
    return fig, ax


# ============================================================
# 1) Tx 흐름 (세로 폭포)
# ============================================================
fig, ax = new_ax(11, 15, "Tx — 이체 / 정산 흐름")

ax.text(50, 95.5, "이체 화면 검증(한도·잔액·계좌검증) 통과 후 — tx-precheck 그림 참고",
        ha="center", fontsize=8, color="#64748b", style="italic")
box(ax, 50, 92, 34, 5, "이체 실행 요청  (transfer/confirm)", C_GRAY, E_GRAY, 11, True)
arrow(ax, 50, 89.5, 50, 86.5, "POST /api/transfer")
box(ax, 50, 83, 44, 6, "transfer.py · execute_transfer()\n멱등키(idempotency) 중복 검사", C_BLUE, E_BLUE, 10.5)
arrow(ax, 50, 80, 50, 77)
box(ax, 50, 74, 24, 5, "어느 은행?", C_AMBER, E_AMBER, 12, True)

# 왼쪽: 같은 은행 (동기)
arrow(ax, 42, 73.5, 22, 67, "같은 은행", rad=-0.15)
box(ax, 20, 62, 30, 9, "DB 트랜잭션 (원자적)\n내 잔액 -  /  상대 +\nstatus = SETTLED", C_GREEN, E_GREEN, 10)
arrow(ax, 20, 57.5, 20, 52)
box(ax, 20, 48, 26, 6, "즉시 완료\ncomplete 화면", C_GREEN, E_GREEN, 10.5, True)

# 오른쪽: 타행 (비동기)
arrow(ax, 58, 73.5, 74, 70, "타행", rad=0.15)
box(ax, 76, 65, 34, 9, "DB 트랜잭션  (트랜잭션 경계)\n내 잔액 즉시 차감\nstatus = PENDING", C_AMBER, E_AMBER, 10)
ax.text(76, 59.2, "→ 사용자에겐 PENDING 즉시 응답", ha="center", fontsize=8.5, color="#92400e", style="italic")
arrow(ax, 76, 60.3, 76, 56.5, "커밋 후 발행")
box(ax, 76, 53, 36, 7, "PRODUCER\nsend_event(key = transfer_id)\n멱등 producer · acks=all", C_PURP, E_PURP, 9.5)
arrow(ax, 76, 49.5, 76, 46.5)
box(ax, 76, 43, 36, 5.5, "TOPIC\ntransfer.settlement.requested", C_PURP, E_PURP, 9.5, True)
arrow(ax, 76, 40.2, 76, 37.2)
box(ax, 76, 33.5, 38, 7, "CONSUMER  (group · 백그라운드)\n수동 offset commit\n= at-least-once (유실 0)", C_PURP, E_PURP, 9.5)
arrow(ax, 76, 30, 76, 27)
box(ax, 76, 23, 38, 7.5, "핸들러 handle_settlement_requested\n① 멱등 가드 (끝난건 skip)\n② 타행에 정산 요청 → 회신 대기", C_BLUE, E_BLUE, 9.5)

# 결과 세 갈래 (성공/거절/무응답)
arrow(ax, 67, 19.5, 50, 13, "성공 회신", ec=E_GREEN, rad=-0.1)
box(ax, 38, 9, 30, 6, "status = SETTLED\n(+ 완료 알림)", C_GREEN, E_GREEN, 10, True)
arrow(ax, 85, 19.5, 96, 13, "거절 회신", ec=E_RED, rad=0.1, lx=93, ly=17)
box(ax, 84, 9, 28, 6, "REVERSED\n돈 복원 (+ 알림)", C_RED, E_RED, 10, True)
ax.text(60, 3, "+ 무응답(timeout) → IN_DOUBT → 정산 대사로 회수 (tx-settlement-recon 그림 참고)",
        ha="center", fontsize=8, color="#92400e", style="italic")

# DLQ 가지
arrow(ax, 95, 23, 99, 33, "핸들러 3회\n재시도 실패", ec=E_RED, rad=0.25, lx=99.5, ly=29, fs=8)
box(ax, 95, 40, 22, 7, ".dlq 토픽\nDLQ 격리\n(poison pill)", C_RED, E_RED, 9, True, ls="--")

fig.tight_layout()
fig.savefig(os.path.join(OUT, "tx-flow.png"), dpi=150, bbox_inches="tight", facecolor="white")
plt.close(fig)

# ============================================================
# 1b) Tx — 이체 화면 검증 (이체 실행 전)
# ============================================================
fig, ax = new_ax(11, 12, "Tx (실행 전) — 이체 화면 검증")

box(ax, 50, 94, 36, 4.5, "이체 화면  (transfer/page.tsx)", C_GRAY, E_GRAY, 10.5, True)
arrow(ax, 50, 91.7, 50, 88.7, "GET /api/transfer/init  (TR-001)", fs=8)
box(ax, 50, 85, 58, 5.5, "① 출금계좌 잔액 + 이체한도(1일/1회) 조회 → 화면 표시\nbalance · daily/once limit", C_BLUE, E_BLUE, 9)
arrow(ax, 50, 82, 50, 79, "금액·받는계좌 입력", fs=8)
box(ax, 50, 75.5, 24, 4.5, "받는 은행?", C_AMBER, E_AMBER, 11, True)

# 계좌 검증 — 당행 / 타행 분기 (POST /verify-account)
arrow(ax, 40, 75, 22, 68, "당행(098)", ec=E_GREEN, rad=-0.12)
box(ax, 19, 62.5, 30, 7, "② 계좌검증 — 당행\nDB 즉시 조회\n_verify_intra_bank", C_GREEN, E_GREEN, 9)

arrow(ax, 60, 75, 76, 69, "타행", ec=E_PURP, rad=0.12)
box(ax, 79, 64, 34, 7.5, "② 계좌검증 — 타행\nKafka request-reply\nsend_event(verify.requested)", C_PURP, E_PURP, 8.5)
arrow(ax, 79, 60, 79, 56.5, ec=E_PURP)
box(ax, 79, 51.5, 34, 7, "외부은행 시뮬 컨슈머\n→ verify.replies 회신\ncorrelation_id Future · 3s", C_PURP, E_PURP, 8.5)
ax.text(79, 46.5, "타임아웃·브로커다운 시 진행 허용 (후속 reverse)", ha="center",
        fontsize=7.5, color="#7c3aed", style="italic")

# 검증 결과 합류
arrow(ax, 19, 59, 42, 42, ec=E_GREEN, rad=0.1)
arrow(ax, 79, 48, 58, 42, ec=E_PURP, rad=0.1)
box(ax, 50, 38.5, 48, 5, "예금주·계좌 존재 확인 — 없으면 거부 (422)", C_GRAY, E_GRAY, 9, True)
arrow(ax, 50, 36, 50, 33)
box(ax, 50, 29.5, 52, 5, "③ 화면 체크 :  금액 ≤ 잔액 ?   ·   ≤ 한도 ?", C_AMBER, E_AMBER, 9.5, True)
arrow(ax, 50, 27, 50, 23.5, "PIN/비밀번호 입력", fs=8)
box(ax, 50, 19.5, 52, 5.5, "이체 실행  POST /api/transfer  (TR-002)\nexecute_transfer() · Idempotency-Key 필수", C_GREEN, E_GREEN, 9, True)
ax.text(50, 13.5, "실행 단계에서 서버가 다시 검증 :  멱등키 → PIN → 출금계좌 본인 → 입금계좌 재검증 → 잔액(FOR UPDATE)",
        ha="center", fontsize=7.5, color="#475569", style="italic")
arrow(ax, 50, 16.7, 50, 9.5, ec=E_GRAY)
box(ax, 50, 6, 38, 4.5, "→ tx-flow (채널 분기 · 정산)", "#f8fafc", E_GRAY, 9, True, ls="--")

fig.tight_layout()
fig.savefig(os.path.join(OUT, "tx-precheck.png"), dpi=150, bbox_inches="tight", facecolor="white")
plt.close(fig)

# ============================================================
# 1c) Tx — 타행 정산 (이벤트 기반) + 미결 대사
# ============================================================
fig, ax = new_ax(12, 11.5, "Tx — 타행 정산 (이벤트 기반) + 미결 대사")

# 정상 흐름 (왼쪽 세로)
box(ax, 30, 92, 42, 5, "정산 핸들러\nhandle_settlement_requested", C_BLUE, E_BLUE, 9)
arrow(ax, 30, 89, 30, 84.5, "publish (논블로킹·안 기다림)", fs=7.5, lx=30, ly=86.7)
box(ax, 30, 80, 44, 6, "외부은행(타행) 시뮬\n처리 후 settlement.completed 발행", C_PURP, E_PURP, 8.5)
ax.text(30, 75.3, "결과 = 외부은행 원장의 진실", ha="center", fontsize=7, color="#7c3aed", style="italic")
arrow(ax, 30, 76.8, 30, 70, "완료 이벤트", fs=8)
box(ax, 30, 64.5, 46, 6, "완료 컨슈머\nhandle_settlement_completed\n(정산 종결은 여기 한 곳)", C_PURP, E_PURP, 8.5, True)
arrow(ax, 20, 61, 14, 52, "SETTLED", ec=E_GREEN, rad=-0.1, fs=8)
box(ax, 13, 47, 22, 5, "SETTLED", C_GREEN, E_GREEN, 9.5, True)
arrow(ax, 40, 61, 47, 52, "REVERSED", ec=E_RED, rad=0.1, fs=8)
box(ax, 49, 46.5, 24, 6, "REVERSED\n(보상=출금복원)", C_RED, E_RED, 9, True)

# 대사 backstop (오른쪽)
box(ax, 84, 80, 30, 8, "완료 이벤트 / 요청 유실\n→ 이체 PENDING 유지\n(출금 복원 안 함)", C_AMBER, E_AMBER, 8.5, True)
arrow(ax, 84, 76, 84, 70, ec=E_AMBER)
box(ax, 84, 64.5, 32, 6, "대사 워커 (5초)\nIN_DOUBT 표시 + QUERY 재조회", C_AMBER, E_AMBER, 8.5, True)
arrow(ax, 68, 64, 52, 78, "외부은행이 알면\ncompleted 재발행", ec=E_AMBER, rad=0.35, fs=7)
arrow(ax, 84, 61, 84, 55, "30s 넘게 미확정", fs=7.5)
box(ax, 84, 49.5, 32, 6, "MANUAL_REVIEW\n+ 운영자 알림 (수동)", C_GRAY, E_GRAY, 8.5, True)

ax.text(50, 34, "무응답을 '실패'로 단정해 환불하면 — 상대는 이미 받았는데 우리도 복원 = 이중지급.",
        ha="center", fontsize=9, color="#b91c1c", fontweight="bold")
ax.text(50, 29.5, "그래서 무응답은 미결로 두고, 진실을 추측 없이 재조회(reconciliation)로 확정한다.",
        ha="center", fontsize=9, color="#475569")
ax.text(50, 23,
        "카프카 = '응답 올 때까지 재호출'(동기 RPC)이 아니라  →  at-least-once 재전달 + 완료 이벤트 + 대사로 분담",
        ha="center", fontsize=8.5, color="#0f172a",
        bbox=dict(boxstyle="round,pad=0.4", fc="#fef9c3", ec=E_AMBER))
ax.text(50, 17.5, "외부은행은 완료 이벤트가 유실돼도 원장에 진실을 남겨 대사로 회수된다.",
        ha="center", fontsize=8, color="#64748b", style="italic")

fig.tight_layout()
fig.savefig(os.path.join(OUT, "tx-settlement-recon.png"), dpi=150, bbox_inches="tight", facecolor="white")
plt.close(fig)

# ============================================================
# 2) Tx — 토픽 내부 = 파티션
# ============================================================
fig, ax = new_ax(11, 8.5, "Tx — 토픽 안 = 파티션 (병렬 처리의 단위)")

# 토픽 큰 박스
box(ax, 50, 70, 80, 30, "", "#faf5ff", E_PURP, 10)
ax.text(50, 82, "TOPIC : transfer.settlement.requested", ha="center", fontsize=12,
        fontweight="bold", color=E_PURP)

# 파티션 3줄 (offset 셀)
def partition_row(y, name, n):
    ax.text(18, y, name, ha="right", va="center", fontsize=10, fontweight="bold", color="#6d28d9")
    for i in range(n):
        bx = 24 + i * 9
        box(ax, bx, y, 7, 4, f"off {i}", "white", E_PURP, 8)

partition_row(76, "파티션 0 :", 5)
partition_row(70, "파티션 1 :", 3)
partition_row(64, "파티션 2 :", 4)

ax.text(50, 58, "key = transfer_id 를 해시 → 어느 파티션에 넣을지 결정  (같은 key = 같은 파티션 = 순서 보장)",
        ha="center", fontsize=9.5, color="#475569",
        bbox=dict(boxstyle="round,pad=0.3", fc="#fef3c7", ec=E_AMBER))

# 컨슈머 그룹
for i, x in enumerate([24, 50, 76]):
    arrow(ax, x, 62, x, 40, ec=E_PURP)
    box(ax, x, 34, 22, 7, f"Consumer {i}\n(concurrency)", C_PURP, E_PURP, 9.5)
box(ax, 50, 22, 80, 6, "Consumer Group  —  카프카가 파티션을 멤버끼리 겹치지 않게 분배 (파티션 N개 = 병렬도 N배)",
    C_GRAY, E_GRAY, 9.5)
ax.text(50, 12, "offset = 파티션 안의 줄 번호.  처리 성공 후에만 '여기까지' 도장(commit) → at-least-once",
        ha="center", fontsize=9, color="#475569")

fig.tight_layout()
fig.savefig(os.path.join(OUT, "tx-partition.png"), dpi=150, bbox_inches="tight", facecolor="white")
plt.close(fig)

# ============================================================
# 3) RAG 흐름
# ============================================================
fig, ax = new_ax(12, 13, "RAG — 챗봇 검색·생성 흐름")

# 오프라인 준비 띠
box(ax, 50, 91, 92, 7, "", "#f8fafc", E_GRAY, 9, ls="--")
ax.text(7, 94, "사전 준비\n(오프라인)", ha="left", fontsize=8.5, color="#64748b", style="italic")
box(ax, 24, 91, 28, 4.5, "약관·FAQ·상품·SOP (.md)", "white", E_GRAY, 8)
arrow(ax, 38.5, 91, 45, 91, "청킹", fs=8)
box(ax, 57, 91, 20, 5, "임베딩\nko-sroberta · 768d", "white", E_GRAY, 8)
arrow(ax, 67.5, 91, 72, 91)
box(ax, 84, 91, 22, 4.5, "AI_FAQ (pgvector)", "white", E_PURP, 8)
ax.text(60, 86.3, "청킹 = 규칙 기반 (약관 ## 조항 / FAQ Q&A 단위)   ·   "
        "임베딩 = jhgan/ko-sroberta-multitask (범용 한국어 768d)",
        ha="center", fontsize=6.8, color="#64748b", style="italic")

# 온라인 — 신원(audience)은 질문 받기 전, 인증에서 이미 확정됨
box(ax, 16, 84, 27, 5.5, "로그인 / 엔드포인트에서\n신원 확정 (USER / ADMIN)", C_GREEN, E_GREEN, 8.5, True)
arrow(ax, 14, 81.2, 14, 78.3, "audience\n들고", fs=7, lx=7, ly=79.7)
box(ax, 14, 76, 20, 4.5, "질문", C_GRAY, E_GRAY, 11, True)
arrow(ax, 14, 73.6, 14, 72.2)
box(ax, 18, 69, 34, 6, "① 쿼리 정규화 (+ 확장)\n\"디에스알\" → \"DSR\"", C_BLUE, E_BLUE, 9.5)
arrow(ax, 35, 69, 47, 69, "② 임베딩", fs=9)
box(ax, 64, 69, 32, 7, "ko-sroberta (768d) 임베딩\n정규화(normalize)\n= 인덱싱과 같은 모델", C_BLUE, E_BLUE, 8.5)
arrow(ax, 64, 66, 56, 60, rad=0.1)

# 앞단에서 정해진 신원(audience)으로 검색 범위만 좁힘 (여기서 새로 체크 X)
box(ax, 12, 55, 21, 11, "정해진 권한(audience)으로\n검색 범위 적용\nUSER : USER·BOTH\nADMIN : +ADMIN(SOP)", C_AMBER, E_AMBER, 8, True)
arrow(ax, 22.5, 55, 25, 55, ec=E_AMBER)

box(ax, 52, 55, 50, 8, "③ RETRIEVER (검색)\npgvector 코사인거리 <=>  ·  top-k = 5\nWHERE AUDIENCE_CD = 권한 범위", C_PURP, E_PURP, 9.5)
ax.text(13, 47, "ADMIN 전용 자료(SOP)는\nUSER 검색결과에 안 섞임", ha="center", fontsize=7.5, color="#92400e", style="italic", linespacing=1.3)

# 기각 곁가지 (점선)
box(ax, 92, 55, 13, 7, "하이브리드\n· 리랭커\n(실험→기각)", "#f8fafc", E_RED, 8, ls="--", tc="#b91c1c")
arrow(ax, 77, 55, 85, 55, ec=E_RED, rad=0)

arrow(ax, 50, 51, 50, 47)
box(ax, 50, 43.5, 40, 5.5, "④ distance(거리) = 신뢰도 ?", C_AMBER, E_AMBER, 11, True)

# tier 4갈래
arrow(ax, 33, 42, 16, 33, "≤ 0.30", ec=E_GREEN, rad=-0.1)
box(ax, 13, 28, 22, 7, "KEYWORD\n본문 그대로\n(HIGH)", C_GREEN, E_GREEN, 9, True)
arrow(ax, 42, 41, 38, 33, "0.30~0.50", ec=E_GREEN, fs=8.5)
box(ax, 37, 28, 20, 7, "FAQ\n본문 그대로\n(MEDIUM)", C_GREEN, E_GREEN, 9, True)
arrow(ax, 58, 41, 62, 33, "0.50~0.70\n또는 ADMIN", ec=E_BLUE, fs=8)
box(ax, 64, 28, 22, 7, "VECTOR\nLLM 합성 필요", C_BLUE, E_BLUE, 9.5, True)
arrow(ax, 67, 42, 90, 35, "> 0.70", ec=E_RED, rad=0.1)
box(ax, 91, 30, 16, 7, "⑤ 거절\n\"못 찾음\"\n환각 방어", C_RED, E_RED, 9, True)

# 생성
arrow(ax, 64, 24.5, 64, 20)
box(ax, 64, 16, 40, 7, "⑥ Generation (LLM)\n프롬프트 = 시스템 + 검색된 약관\n(캐시 hit면 LLM 스킵)", C_PURP, E_PURP, 9.5)
box(ax, 33, 6, 52, 6, "답변 + sources(근거) + actions(버튼)\n+ Faithfulness 평가 · trace 기록", C_GREEN, E_GREEN, 10, True)
arrow(ax, 13, 24.5, 20, 9.2, ec=E_GREEN, rad=-0.15)   # KEYWORD → 답변
arrow(ax, 37, 24.5, 33, 9.2, ec=E_GREEN, rad=0.1)     # FAQ → 답변
arrow(ax, 58, 12.5, 48, 9.2, ec=E_PURP, rad=0.1)      # Generation → 답변

fig.tight_layout()
fig.savefig(os.path.join(OUT, "rag-flow.png"), dpi=150, bbox_inches="tight", facecolor="white")
plt.close(fig)

print("OK:", os.listdir(OUT))
