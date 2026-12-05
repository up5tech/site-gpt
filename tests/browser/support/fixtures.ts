/**
 * Shared fixtures for the V6-32 browser smoke suite.
 *
 * Three things live here:
 *
 * 1. **A network fence.** Every request the page makes is inspected and
 *    anything that is not the SPA origin or the API origin is aborted. The
 *    suite must never reach the public internet (a CDN font, an analytics
 *    beacon, a remote avatar): a smoke test that silently depends on the
 *    network is not reproducible, and D10 keeps this run free of third-party
 *    traffic.
 *
 * 2. **Per-visitor rate-limit buckets.** The registration and sign-in
 *    endpoints are limited per client IP (3 registrations an hour, 10 sign-ins
 *    a minute), and a browser suite creates more than three accounts. The API
 *    resolves the client address proxy-aware (`services/ratelimit.py`
 *    `_client_ip`): a peer on loopback may forward `X-Forwarded-For`, so the
 *    suite gives every simulated visitor its own address. The limiter itself is
 *    covered by `tests/test_ratelimit.py`; this suite is about the journey,
 *    not about the limiter.
 *
 * 3. **Fixture helpers** that create the disposable account, website and
 *    settings a journey needs, through the API rather than through the UI, so
 *    a spec asserts the journey it is about and not the setup.
 */
import {
  test as base,
  expect,
  type APIRequestContext,
  type Page,
} from '@playwright/test';
import { API_URL, BASE_URL } from './env';

export interface Account {
  company_name: string;
  first_name: string;
  last_name: string;
  email: string;
  password: string;
  token: string;
}

export interface Website {
  id: string;
  name: string;
  url: string | null;
}

const ALLOWED_ORIGINS = new Set<string>([BASE_URL, API_URL]);

/** The two endpoints the suite drives more than once per run. */
const LIMITED_PATHS = ['/api/register', '/api/token'];

/** One client address per browser project, so the two never share a bucket. */
const VISITOR_IPS: Record<string, string> = {
  'desktop-chromium': '198.51.100.10',
  'mobile-chromium': '198.51.100.11',
};

/**
 * A distinct, syntactically valid client address for one fixture account.
 *
 * The address is derived from the account's own unique suffix, so it is stable
 * for that account and different for every other one — even when two spec
 * files run in separate module scopes, where a counter would restart.
 */
export function fixtureIpFor(key: string): string {
  // FNV-1a: a small, dependency-free hash of the unique suffix.
  let hash = 0x811c9dc5;
  for (let index = 0; index < key.length; index += 1) {
    hash ^= key.charCodeAt(index);
    hash = Math.imul(hash, 0x01000193) >>> 0;
  }
  const n = (hash % 0xffffff) + 1;
  return `198.${(n >> 16) & 0xff}.${(n >> 8) & 0xff}.${n & 0xff}`;
}

function visitorIp(projectName: string): string {
  return VISITOR_IPS[projectName] ?? '198.51.100.12';
}

function originOf(url: string): string | null {
  try {
    return new URL(url).origin;
  } catch {
    return null;
  }
}

/** A value unique per run, so a second run never collides with the first. */
export function uniqueSuffix(): string {
  return `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 8)}`;
}

/** The credentials of a company that does not exist yet. */
export function newAccount(): Omit<Account, 'token'> {
  const suffix = uniqueSuffix();
  return {
    company_name: `Browser Smoke Co ${suffix}`,
    first_name: 'Smoke',
    last_name: 'Tester',
    email: `smoke-${suffix}@example.test`,
    password: 'Browser-Smoke-Password-1',
  };
}

/**
 * Register a company through the API and return its credentials plus a token.
 * The journey spec that is *about* registration does it through the form; the
 * other journeys only need an account to exist.
 */
export async function registerAccount(
  request: APIRequestContext,
): Promise<Account> {
  const account = newAccount();
  const headers = { 'X-Forwarded-For': fixtureIpFor(account.email) };

  const registered = await request.post(`${API_URL}/api/register`, {
    data: account,
    headers,
  });
  expect(
    registered.ok(),
    `register failed: ${registered.status()} ${await registered.text()}`,
  ).toBeTruthy();

  const signedIn = await request.post(`${API_URL}/api/token`, {
    data: { email: account.email, password: account.password },
    headers,
  });
  expect(
    signedIn.ok(),
    `login failed: ${signedIn.status()} ${await signedIn.text()}`,
  ).toBeTruthy();
  const body = (await signedIn.json()) as { access_token: string };
  return { ...account, token: body.access_token };
}

/** Create a website for the account, through the admin API. */
export async function createWebsite(
  request: APIRequestContext,
  account: Account,
): Promise<Website> {
  const created = await request.post(`${API_URL}/api/websites/`, {
    headers: { Authorization: `Bearer ${account.token}` },
    data: {
      name: `Smoke Site ${uniqueSuffix()}`,
      url: 'https://example.test',
      description: '',
      site_map_url: '',
      status: 'active',
    },
  });
  expect(
    created.ok(),
    `website creation failed: ${created.status()} ${await created.text()}`,
  ).toBeTruthy();
  return (await created.json()) as Website;
}

/** Set a company setting (the assistant's name, for example). */
export async function putSetting(
  request: APIRequestContext,
  account: Account,
  key: string,
  value: string,
): Promise<void> {
  const saved = await request.put(`${API_URL}/api/settings/`, {
    headers: { Authorization: `Bearer ${account.token}` },
    data: [{ key, value }],
  });
  expect(
    saved.ok(),
    `setting ${key} failed: ${saved.status()} ${await saved.text()}`,
  ).toBeTruthy();
}

/**
 * Sign the browser in without using the sign-in form: the token is the one
 * the API already issued, and the console reads it from `localStorage` exactly
 * as the login page writes it.
 */
export async function signIn(page: Page, account: Account): Promise<void> {
  await page.addInitScript((token) => {
    window.localStorage.setItem('access_token', token);
  }, account.token);
}

/**
 * The HTML of a page that embeds the widget the way a customer's site does:
 * the API's own `widget.js`, with the config keys the install snippet writes.
 *
 * The page is served from the **API's** origin on purpose. A page on a second
 * loopback origin would be blocked by Chrome's Private Network Access (a
 * cross-origin script load into the loopback address space needs an explicit
 * opt-in header the API does not send), which would make the result depend on
 * a browser policy rather than on the widget. On one origin the widget boots
 * exactly as it does on the hosted page, and the widget's own origin rules are
 * covered by `tests/test_embed_origin.py` on the server side.
 */
export function widgetEmbedHtml(websiteId: string): string {
  const config = {
    apiUrl: API_URL,
    website_id: websiteId,
    displayMode: 'bubble',
  };
  return `<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>Widget embed fixture</title>
  </head>
  <body>
    <h1>Customer page</h1>
    <script>
      window.ChatWidgetConfig = ${JSON.stringify(config)};
    </script>
    <script src="${API_URL}/widget.js" async></script>
  </body>
</html>`;
}

/**
 * Serve the widget-embed fixture on the API's origin. Playwright routes are
 * matched newest-first, so this handler answers before the network fence.
 */
export async function serveWidgetEmbed(
  page: Page,
  websiteId: string,
): Promise<void> {
  const html = widgetEmbedHtml(websiteId);
  await page.route(/\/__widget-embed-fixture$/, (route) =>
    route.fulfill({
      status: 200,
      contentType: 'text/html; charset=utf-8',
      body: html,
    }),
  );
}

export const test = base.extend<{ blockExternal: void }>({
  blockExternal: [
    async ({ page }, use, testInfo) => {
      const visitor = visitorIp(testInfo.project.name);
      // Diagnostics are off by default: the suite expects a provider-free
      // failure (a 500 on the chat path) and a 404 on the disabled platform
      // console, and neither is a defect. `BROWSER_DIAGNOSTICS=1` prints them.
      const diagnostics = !!process.env.BROWSER_DIAGNOSTICS;
      const tag = `[browser:${testInfo.project.name}]`;
      page.on('console', (message) => {
        if (diagnostics && (message.type() === 'error' || message.type() === 'warning')) {
          process.stdout.write(
            `${tag} ${message.type()}: ${message.text()} (${message.location().url})\n`,
          );
        }
      });
      page.on('pageerror', (error) => {
        process.stdout.write(`${tag} pageerror: ${error.message}\n`);
      });
      page.on('response', (response) => {
        if (!diagnostics || response.status() < 400) return;
        process.stdout.write(
          `${tag} ${response.status()} ${response.request().method()} ${response.url()}\n`,
        );
      });
      await page.route('**/*', (route) => {
        const request = route.request();
        const url = request.url();
        if (url.startsWith('data:') || url.startsWith('blob:')) {
          return route.continue();
        }
        const origin = originOf(url);
        if (!origin || !ALLOWED_ORIGINS.has(origin)) {
          return route.abort('blockedbyclient');
        }
        if (origin === API_URL && LIMITED_PATHS.some((path) => url.includes(path))) {
          return route.continue({
            headers: { ...request.headers(), 'x-forwarded-for': visitor },
          });
        }
        return route.continue();
      });
      await use();
    },
    { auto: true },
  ],
});

export { expect, API_URL, BASE_URL };
