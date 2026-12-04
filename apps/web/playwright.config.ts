import { defineConfig, devices } from "@playwright/test";

// Two projects:
// - mocked: the widget and the console against canned api responses (tests/mocked). A test
//   server on :3150 with a stand-in api on :3199 (tests/mock-api.mjs) for the calls the
//   Next.js server makes: the widget lookup (proxy.ts), the console's sign-in and endpoints.
//   The browser's chat calls are intercepted by each test. No models, no cost. It runs after
//   warm-up (tests/warm-up), which opens the widget once so that its first compile isn't in a test.
// - live: a real conversation per brand against the running stack (tests/live), on :3000
//   (the origin the tenants allow). Run with `make e2e-live`.
const live = process.env.SOLVESTAR_LIVE === "1";
const MOCK_API = "http://localhost:3199";

export default defineConfig({
  testDir: "tests",
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? "github" : "list",
  use: { trace: "retain-on-failure" },
  projects: [
    {
      name: "warm-up",
      testDir: "tests/warm-up",
      testMatch: /.*\.setup\.ts/,
      timeout: 90_000,
      use: { ...devices["Desktop Chrome"], baseURL: "http://localhost:3150" },
    },
    {
      name: "mocked",
      testDir: "tests/mocked",
      dependencies: ["warm-up"],
      // 10 seconds for each check: the dev server compiles each console action on its first use.
      expect: { timeout: 10_000 },
      use: { ...devices["Desktop Chrome"], baseURL: "http://localhost:3150" },
    },
    {
      name: "live",
      testDir: "tests/live",
      timeout: 120_000,
      use: { ...devices["Desktop Chrome"], baseURL: "http://localhost:3000" },
    },
  ],
  webServer: live
    ? {
        command: "pnpm exec next dev --port 3000",
        url: "http://localhost:3000",
        reuseExistingServer: true,
        timeout: 120_000,
      }
    : [
        { command: "node tests/mock-api.mjs", url: `${MOCK_API}/healthz`, reuseExistingServer: false },
        {
          command: "pnpm exec next dev --port 3150",
          url: "http://localhost:3150",
          reuseExistingServer: false,
          timeout: 120_000,
          env: {
            SOLVESTAR_API_URL: MOCK_API,
            NEXT_DIST_DIR: ".next-test",
            CONSOLE_OIDC_ISSUER: `${MOCK_API}/oidc`,
            CONSOLE_SESSION_SECRET: "test-session-secret-0123456789abcdef",
            SOLVESTAR_ANALYTICS_WEBSITE_ID: "test-website",
            SOLVESTAR_ANALYTICS_URL: `${MOCK_API}/umami`,
            // As on the demo (4.11); the tour without one is tested on its own (try.spec.ts).
            SOLVESTAR_PUBLIC_PASSWORD: "test-password",
          },
        },
      ],
});
