import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // The Playwright tests run their own server next to `make run-web`, with its own build dir.
  distDir: process.env.NEXT_DIST_DIR ?? ".next",
  // A self-contained server for the image (infra/docker/web.Dockerfile).
  output: "standalone",
  // The dev-mode badge would sit inside the widget, over the message box.
  devIndicators: false,
  // Don't let `next dev` write an AGENTS.md for coding agents into the project.
  agentRules: false,
  // The widget is framed by other sites; every other page may only be framed by this app.
  async headers() {
    return [
      {
        source: "/((?!widget$).*)",
        headers: [{ key: "Content-Security-Policy", value: "frame-ancestors 'self'" }],
      },
    ];
  },
};

export default nextConfig;
