import path from "node:path";
import type { NextConfig } from "next";

// This dashboard lives inside a larger repository; pin the root so Next.js
// does not pick up files from the parent project.
const root = path.resolve(process.cwd());

const nextConfig: NextConfig = {
  output: "standalone",
  outputFileTracingRoot: root,
  turbopack: { root },
};

export default nextConfig;
