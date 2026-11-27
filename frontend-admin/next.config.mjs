/** @type {import('next').NextConfig} */
// 프록시 대상 백엔드. 기본은 지금처럼 호스트 8001. 검증용 다른 백엔드에 붙일 때만 BACKEND_ORIGIN 으로 바꿈.
const BACKEND_ORIGIN = process.env.BACKEND_ORIGIN || "http://localhost:8001";

const nextConfig = {
  reactStrictMode: true,
  // Cloudflare Tunnel 외부 공개용: same-origin /api → 호스트 백엔드(8001) 프록시.
  async rewrites() {
    return [
      { source: "/api/:path*", destination: `${BACKEND_ORIGIN}/api/:path*` },
    ];
  },
};

export default nextConfig;
