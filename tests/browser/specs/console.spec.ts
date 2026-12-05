/**
 * The console's own pages (settings) and the operator surface's role
 * separation.
 *
 * The platform console is off in this fixture (`PLATFORM_CONSOLE_ENABLED`
 * defaults to false, and D5 keeps it off until an operator network or MFA
 * exists). So `/platform` must not expose operator functionality: an
 * anonymous visitor is sent to the login page, and a tenant admin sees the
 * console's "not enabled" state rather than the operator's own navigation.
 */
import { expect, registerAccount, signIn, test } from '../support/fixtures';

test.describe('the console and the operator surface', () => {
  test('the settings page renders for the signed-in admin', async ({
    page,
    request,
  }) => {
    const account = await registerAccount(request);
    await signIn(page, account);

    await page.goto('/app/settings');

    await expect(page.getByRole('heading', { level: 2, name: 'Settings' })).toBeVisible();
    await expect(page.getByRole('tab', { name: 'Profile' })).toBeVisible();
    await expect(page.getByRole('tab', { name: 'Widget' })).toBeVisible();
    // The console's own navigation is present here — this is the signed-in
    // shell, not the public one.
    await expect(page.getByRole('link', { name: 'Websites' })).toBeVisible();
  });

  test('an anonymous visitor is sent away from the platform console', async ({
    page,
  }) => {
    await page.goto('/platform');

    await expect(page).toHaveURL(/\/login$/);
    await expect(page.getByText('Operator surface')).toHaveCount(0);
  });

  test('a tenant admin is not given platform console access', async ({
    page,
    request,
  }) => {
    const account = await registerAccount(request);
    await signIn(page, account);

    await page.goto('/platform');

    // The console is disabled, so the surface explains that instead of
    // rendering the operator's navigation.
    await expect(page.getByText('Platform console is not enabled')).toBeVisible();
    await expect(page.getByText('Operator surface')).toHaveCount(0);
    await expect(page.getByRole('menuitem', { name: 'Plans & pricing' })).toHaveCount(
      0,
    );
    await expect(page.getByRole('menuitem', { name: 'Companies' })).toHaveCount(0);
  });
});
