/**
 * Keyboard navigation — a recorded check, not a full audit.
 *
 * Two facts are pinned:
 *
 * 1. The marketing shell's **first** tab stop is the skip link, so a keyboard
 *    user can jump past the navigation to the content, and activating it moves
 *    the target to the main region.
 * 2. The login form's **focus order** is email → password → submit, so the
 *    form can be completed without a mouse.
 *
 * The console's own keyboard behaviour is not audited here: it is a large
 * antd surface whose order changes with the tab that is open, and a smoke
 * suite that asserted on it would break on every antd upgrade.
 */
import { expect, test, type Page } from '../support/fixtures';

interface Focused {
  tag: string;
  type: string;
  id: string;
  className: string;
  text: string;
  label: string;
}

async function focused(page: Page): Promise<Focused> {
  return page.evaluate(() => {
    const element = document.activeElement as HTMLElement | null;
    if (!element) {
      return { tag: '', type: '', id: '', className: '', text: '', label: '' };
    }
    return {
      tag: element.tagName.toLowerCase(),
      type: element.getAttribute('type') ?? '',
      id: element.id,
      className: element.className ? element.className.toString() : '',
      text: (element.textContent ?? '').trim().slice(0, 80),
      label: element.getAttribute('aria-label') ?? '',
    };
  });
}

test.describe('keyboard navigation', () => {
  test('the landing page starts with the skip link', async ({ page }) => {
    await page.goto('/');

    await page.keyboard.press('Tab');
    const first = await focused(page);
    expect(first.className).toContain('marketing-skip-link');

    // Activating it points the browser at the main region.
    await page.keyboard.press('Enter');
    await expect(page).toHaveURL(/#main$/);
  });

  test('the login form can be completed with the keyboard alone', async ({
    page,
  }) => {
    await page.goto('/login');

    // The form's own order is checked against the elements the page really
    // renders, not against antd's generated ids.
    const email = page.getByLabel('Email');
    const emailId = await email.getAttribute('id');
    await email.focus();
    const first = await focused(page);
    expect(first.tag).toBe('input');
    expect(first.id).toBe(emailId);

    await page.keyboard.press('Tab');
    const password = await focused(page);
    expect(password.tag).toBe('input');
    expect(password.type).toBe('password');

    await page.keyboard.press('Tab');
    const submit = await focused(page);
    expect(submit.tag).toBe('button');
    expect(submit.text).toContain('Sign in');
  });
});
