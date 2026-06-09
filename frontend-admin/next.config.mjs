/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  // Cloudflare Tunnel 외부 공개용: same-origin /api → 호스트 백엔드(8001) 프록시.
  async rewrites() {
    return [
      { source: "/api/:path*", destination: "http://localhost:8001/api/:path*" },
    ];
  },
};

export default nextConfig;