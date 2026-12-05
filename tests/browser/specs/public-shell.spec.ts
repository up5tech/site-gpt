/**
 * The public marketing shell: `/` and `/pricing` must render without an
 * account, with the public navigation and footer, and without any trace of the
 * console chrome.
 */
import { expect, test } from '../support/fixtures';

test.describe('public marketing shell', () => {
  test('the landing page renders the public shell and no console chrome', async ({
    page,
  }) => {
    await page.goto('/');

    await expect(page.getByRole('heading', { level: 1 })).toContainText(
      'A support chatbot that answers from your own content',
    );
    await expect(page.getByRole('navigation', { name: 'Main' })).toBeVisible();
    await expect(page.getByRole('contentinfo')).toBeVisible();
    await expect(page.getByRole('link', { name: 'Sign in' }).first()).toBeVisible();
    await expect(
      page.getByRole('link', { name: 'Get started' }).first(),
    ).toBeVisible();

    // The console's own navigation must never leak into the public shell.
    await expect(page.locator('a[href="/app/websites"]')).toHaveCount(0);
    await expect(page.getByRole('link', { name: 'Logout' })).toHaveCount(0);
    await expect(page.getByRole('link', { name: 'Settings' })).toHaveCount(0);
  });

  test('the pricing page renders the catalog state and never invents a price', async ({
    page,
  }) => {
    await page.goto('/pricing');

    await expect(
      page.getByRole('heading', { level: 1, name: 'Pricing' }),
    ).toBeVisible();

    // A failed catalog read is an error state, not a price.
    await expect(page.getByText('Pricing is temporarily unavailable')).toHaveCount(
      0,
    );

    // Either the catalog is published (a plan card) or it is empty (the
    // "being finalised" notice). Both are valid; a blank page is not.
    const emptyCatalog = page.getByText('Plans are being finalised');
    const planCards = page.locator('.marketing-plan');
    await expect(emptyCatalog.or(planCards.first())).toBeVisible();
  });
});
