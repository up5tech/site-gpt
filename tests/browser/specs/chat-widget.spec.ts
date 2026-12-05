/**
 * The core chat surface: the hosted chat page (`GET /chat/{website_id}`) and
 * the embeddable widget (`GET /widget.js`).
 *
 * The suite is **provider-free**: no LLM, no embedding model and no
 * credential. It never asserts on a model answer. It asserts that the page
 * and the widget render, and that the chat request path *answers* — either a
 * well-formed response or a controlled provider error, never a hang.
 */
import {
  API_URL,
  createWebsite,
  expect,
  putSetting,
  registerAccount,
  serveWidgetEmbed,
  test,
} from '../support/fixtures';

const ASSISTANT_NAME = 'Smoke Assistant';

test.describe('the hosted chat page and the embeddable widget', () => {
  test('the hosted chat page renders the assistant for its website', async ({
    page,
    request,
  }) => {
    const account = await registerAccount(request);
    const website = await createWebsite(request, account);
    await putSetting(request, account, 'assistant_name', ASSISTANT_NAME);

    const response = await page.goto(`${API_URL}/chat/${website.id}`);
    expect(response?.status()).toBe(200);

    await expect(page).toHaveTitle(ASSISTANT_NAME);
    await expect(page.locator('#chatHeaderName')).toHaveText(ASSISTANT_NAME);
    await expect(page.locator('#chatBox')).toBeVisible();
    // The hosted page fills the viewport, so it has no launcher bubble.
    await expect(page.locator('#toggleBtn')).toBeHidden();
  });

  test('the embedded widget boots and renders its bubble', async ({
    page,
    request,
  }) => {
    const account = await registerAccount(request);
    const website = await createWebsite(request, account);
    await putSetting(request, account, 'assistant_name', ASSISTANT_NAME);

    await serveWidgetEmbed(page, website.id);
    await page.goto(`${API_URL}/__widget-embed-fixture`);

    // The bubble embed shows the launcher and hides the panel until it is
    // opened — the shape every customer snippet has always had.
    await expect(page.locator('#toggleBtn')).toBeVisible();
    await expect(page.locator('#chatBox')).toBeHidden();

    await page.locator('#toggleBtn').click();
    await expect(page.locator('#chatBox')).toBeVisible();
    await expect(page.locator('#chatHeaderName')).toHaveText(ASSISTANT_NAME);
  });

  test('the chat request path answers without a live provider', async ({
    page,
    request,
  }) => {
    const account = await registerAccount(request);
    const website = await createWebsite(request, account);

    // The hosted page is served by the API, so the request below is
    // first-party: no CORS is involved and the body is readable whatever the
    // server answers.
    await page.goto(`${API_URL}/chat/${website.id}`);

    const result = await page.evaluate(async (websiteId) => {
      const res = await fetch('/api/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          website_id: websiteId,
          session_id: 'browser-smoke-session',
          question: 'What can you tell me?',
        }),
      });
      const text = await res.text();
      return { status: res.status, text: text.slice(0, 500) };
    }, website.id);

    // Either a well-formed answer or a controlled provider failure. Never a
    // live model answer, and never a request that hangs.
    expect([200, 400, 401, 403, 429, 500, 502, 503]).toContain(result.status);
    expect(result.text.trim().length).toBeGreaterThan(0);
    if (result.status === 200) {
      const body = JSON.parse(result.text) as { answer?: unknown };
      expect(typeof body.answer).toBe('string');
    }
  });

  test('the widget shows a reply for a visitor message', async ({
    page,
    request,
  }) => {
    const account = await registerAccount(request);
    const website = await createWebsite(request, account);

    await serveWidgetEmbed(page, website.id);
    await page.goto(`${API_URL}/__widget-embed-fixture`);

    await page.locator('#toggleBtn').click();
    await expect(page.locator('#chatBox')).toBeVisible();

    // The widget asks the visitor to introduce themselves first.
    await page.getByLabel('First name').fill('Visitor');
    await page.getByLabel('Last name').fill('Tester');
    await page.getByLabel('Email').fill('visitor@example.test');
    await page.getByRole('button', { name: 'Start chat' }).click();

    const botRows = page.locator('#messages .row.bot');
    await expect(botRows).toHaveCount(1); // the greeting

    await page.locator('#input').fill('What do you offer?');
    await page.locator('#sendBtn').click();

    // The reply is whatever the provider path produced — an answer or the
    // widget's controlled error notice. Its content is never asserted.
    await expect(botRows).toHaveCount(2);
    const reply = (await botRows.nth(1).innerText()).trim();
    expect(reply.length).toBeGreaterThan(0);
  });
});
