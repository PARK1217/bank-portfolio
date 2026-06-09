/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  // Cloudflare Tunnel 외부 공개용: 브라우저가 same-origin /api 로 호출하면
  // Next dev 서버가 호스트의 백엔드(8001)로 프록시 → 백엔드 비공개 + CORS 불필요.
  async rewrites() {
    return [
      { source: "/api/:path*", destination: "http://localhost:8001/api/:path*" },
    ];
  },
  // Windows + Docker bind-mount 환경에서는 inotify 이벤트가 컨테이너로 전파되지 않아
  // dev hot reload 가 누락된다 → 호스트에서 편집해도 화면 반영 안 됨. 폴링으로 보정.
  // dev 모드에서만 적용 (prod build 영향 없음).
  webpack: (config, { dev }) => {
    if (dev) {
      config.watchOptions = {
        poll: 1000,
        aggregateTimeout: 300,
      };
    }
    return config;
  },
};

export default nextConfig;
