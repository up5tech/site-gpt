/**
 * Register, sign in, and the protected console route with its deep link.
 *
 * The register journey is the one that creates a company through the form; the
 * other journeys reuse an account created through the API, because their point
 * is the route and the sign-in, not the sign-up.
 */
import { expect, newAccount, registerAccount, test } from '../support/fixtures';

test.describe('register, sign in and the protected console', () => {
  test('a new company registers and lands signed in on the console', async ({
    page,
  }) => {
    const account = newAccount();

    await page.goto('/register');
    await page.getByLabel('Company Name').fill(account.company_name);
    await page.getByLabel('First Name').fill(account.first_name);
    await page.getByLabel('Last Name').fill(account.last_name);
    await page.getByLabel('Email').fill(account.email);
    await page.getByLabel('Password').fill(account.password);
    await page.getByRole('button', { name: 'Create account' }).click();

    await expect(page).toHaveURL(/\/app$/);
    await expect(page.getByRole('link', { name: 'Websites' })).toBeVisible();
  });

  test('the company just created can sign in again', async ({ page, request }) => {
    const account = await registerAccount(request);

    await page.goto('/login');
    await page.getByLabel('Email').fill(account.email);
    await page.getByLabel('Password').fill(account.password);
    await page.getByRole('button', { name: 'Sign in' }).click();

    await expect(page).toHaveURL(/\/app$/);
    await expect(page.getByRole('link', { name: 'Websites' })).toBeVisible();
  });

  test('an anonymous visitor is sent to the login page and back to the deep link', async ({
    page,
    request,
  }) => {
    const account = await registerAccount(request);

    // A protected console route redirects an anonymous visitor to the login
    // page instead of rendering the console.
    await page.goto('/app');
    await expect(page).toHaveURL(/\/login$/);

    // The same holds for a deep link, and the destination is remembered.
    await page.goto('/app/websites');
    await expect(page).toHaveURL(/\/login$/);

    await page.getByLabel('Email').fill(account.email);
    await page.getByLabel('Password').fill(account.password);
    await page.getByRole('button', { name: 'Sign in' }).click();

    await expect(page).toHaveURL(/\/app\/websites$/);
    await expect(page.getByRole('heading', { level: 2, name: 'Websites' })).toBeVisible();
  });
});
