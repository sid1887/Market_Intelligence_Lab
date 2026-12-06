/** @type {import('next').NextConfig} */
const nextConfig = {
  transpilePackages: ["lightweight-charts"],
  experimental: {
    staleTimes: {
      dynamic: 60,
      static: 300,
    },
  },
};

export default nextConfig;
