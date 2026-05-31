/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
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
