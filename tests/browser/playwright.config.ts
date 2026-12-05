/**
 * V6-32 — browser acceptance smoke.
 *
 * The suite is deliberately its own npm package (`tests/browser/`), so the
 * frontend's build/lint contract (`frontend/package.json`,
 * `frontend/package-lock.json`) is untouched and `npm ci` there keeps working.
 * This package pins its own `@playwright/test` version.
 *
 * Both URLs come from the environment and are never hardcoded:
 *
 *   BASE_URL  the origin that serves the built SPA (vite preview)
 *   API_URL   the origin that serves the API (`/api`, `/widget.js`, `/chat`)
 *
 * `scripts/v6_32/run_browser_smoke.py` starts both and exports the two
 * variables; running `npx playwright test` by hand needs the same two.
 *
 * Two projects run every spec: a desktop viewport (1440x900) and a mobile one
 * (390x844), so one command covers both sizes (V6-32's Done-when).
 *
 * The suite is provider-free: it never needs an LLM, an embedding model, SMTP,
 * Stripe or Redis. It talks to a throwaway database the runner created.
 */
import { defineConfig, devices } from '@playwright/test';

const baseURL = process.env.BASE_URL;
const apiURL = process.env.API_URL;

if (!baseURL) {
  throw new Error(
    'BASE_URL is required: point it at the origin that serves the built SPA ' +
      '(scripts/v6_32/run_browser_smoke.py sets it for you).',
  );
}
if (!apiURL) {
  throw new Error(
    'API_URL is required: point it at the API origin that serves /api, ' +
      '/widget.js and /chat (scripts/v6_32/run_browser_smoke.py sets it for you).',
  );
}

export default defineConfig({
  testDir: './specs',
  // Deterministic: no retries, one worker, so a failing spec is a real
  // regression and the rate limiter sees one registration at a time.
  retries: 0,
  workers: 1,
  fullyParallel: false,
  forbidOnly: !!process.env.CI,
  timeout: 60_000,
  expect: { timeout: 15_000 },
  reporter: [['list']],
  use: {
    baseURL: baseURL.replace(/\/$/, ''),
    actionTimeout: 15_000,
    navigationTimeout: 30_000,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  projects: [
    {
      name: 'desktop-chromium',
      use: {
        ...devices['Desktop Chrome'],
        viewport: { width: 1440, height: 900 },
      },
    },
    {
      name: 'mobile-chromium',
      use: {
        ...devices['Pixel 5'],
        viewport: { width: 390, height: 844 },
      },
    },
  ],
});
