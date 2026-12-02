"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import { toast } from "sonner";
import { api, ApiError } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { showApiError } from "@/lib/toast";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { PasswordInput } from "@/components/ui/password-input";

/** 안전한 next path 검증 — open redirect 방지 (외부 도메인 / 스킴 / //path 차단). */
function safeNextPath(raw: string | null): string {
  if (!raw) return "/dashboard";
  if (!raw.startsWith("/")) return "/dashboard";
  if (raw.startsWith("//")) return "/dashboard";
  return raw;
}

/** SCR-AU-001 로그인 응답 — backend/app/schema/auth.py LoginResponse 와 동일. */
interface LoginResponse {
  access_token: string;
  expires_in: number;
  customer_no: number;
  requires_device_otp: boolean;
  account_tokens: string[];
}

function LoginForm() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const { signIn } = useAuth();
  const [email, setEmail] = useState("park@daon.example");
  const [password, setPassword] = useState("demo1234");
  const [loading, setLoading] = useState(false);

  async function onSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (loading) return;
    setLoading(true);
    try {
      const res = await api.post<LoginResponse>(
        "/api/auth/login",
        { email, password },
        { token: null }, // 로그인 자체엔 기존 JWT 부착 X
      );
      signIn(res.access_token, res.customer_no);
      const next = safeNextPath(searchParams.get("next"));
      router.push(res.requires_device_otp ? "/setup/otp" : next);
    } catch (err) {
      if (err instanceof ApiError && err.code === "E_ACCOUNT_LOCKED") {
        toast.error(err.message, {
          description: "비밀번호 재설정 화면으로 이동해요.",
        });
        router.push("/password/reset");
        return;
      }
      showApiError(err, "로그인에 실패했습니다.");
    } finally {
      setLoading(false);
    }
  }

  return (
    <Card>
        <CardHeader>
          <CardTitle>로그인</CardTitle>
          <CardDescription>이메일과 비밀번호로 로그인하세요.</CardDescription>
        </CardHeader>
        <CardContent>
          <div className="mb-4 rounded-md border border-primary/30 bg-primary/5 px-3 py-2 text-center text-xs text-muted-foreground">
            🔑 데모 계정이 미리 입력돼 있어요 — <span className="font-medium text-foreground">로그인 버튼만</span> 누르면 됩니다.
            <div className="mt-1 text-[11px]">
              AI 호출 기록은 점검을 위해 원문(개인정보 가림)을 최대 30일, 숫자(토큰·비용·시간)는 통계용으로 보관합니다.
            </div>
          </div>
          <form onSubmit={onSubmit} className="space-y-4">
            <div className="space-y-1.5">
              <label htmlFor="email" className="text-xs font-medium text-muted-foreground">
                이메일
              </label>
              <Input
                id="email"
                name="email"
                type="email"
                autoComplete="email"
                required
                maxLength={50}
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                disabled={loading}
              />
            </div>
            <div className="space-y-1.5">
              <label htmlFor="password" className="text-xs font-medium text-muted-foreground">
                비밀번호
              </label>
              <PasswordInput
                id="password"
                name="password"
                autoComplete="current-password"
                required
                minLength={8}
                maxLength={128}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                disabled={loading}
              />
            </div>
            <Button type="submit" className="w-full" disabled={loading}>
              {loading ? "로그인 중…" : "로그인"}
            </Button>
            <p className="text-center text-xs text-muted-foreground">
              계정이 없으신가요?{" "}
              <Link href="/signup" className="text-primary hover:underline">
                회원가입
              </Link>
              {" · "}
              <Link href="/password/reset" className="text-primary hover:underline">
                비밀번호를 잊으셨나요?
              </Link>
            </p>
          </form>
        </CardContent>
      </Card>
  );
}

export default function LoginPage() {
  return (
    <main className="container max-w-md py-16 animate-fade-in">
      <Suspense fallback={<Card><CardHeader><CardTitle>로그인</CardTitle></CardHeader></Card>}>
        <LoginForm />
      </Suspense>
    </main>
  );
}