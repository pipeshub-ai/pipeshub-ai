/**
 * QAFINAL-FU-AXE-2: what the UX captures saw on a phone. The Collections filter chips ran off the right edge with no
 * sign that the row scrolls (its scrollbar is hidden), and a number field's "days" wrapped under its box.
 * Run: npx playwright test --project=responsive tests/e2e/responsive/phone-layout.spec.ts
 */
import type { Page } from '@playwright/test';
import { expect, test } from '../fixtures/base.fixture';

test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, deviceScaleFactor: 1 });

async function settled(page: Page, path: string) {
  await page.goto(path);
  await page.waitForLoadState('networkidle', { timeout: 15_000 }).catch(() => undefined);
}

test('PHONELAYOUT-1: the Collections filter chips stay on screen and say where more of them are', async ({ page }) => {
  await settled(page, '/knowledge-base/');
  const chips = page.locator('.kb-filter-bar-mobile');
  await expect(chips).toBeVisible();
  const row = await chips.evaluate((el) => ({
    right: el.getBoundingClientRect().right,
    width: window.innerWidth,
    overflows: el.scrollWidth > el.clientWidth + 1,
  }));
  expect(row.right).toBeLessThanOrEqual(row.width);
  expect(row.overflows, 'six chips do not fit 390px, so the row scrolls').toBe(true);

  const fade = () => chips.evaluate((el) => getComputedStyle(el).maskImage || getComputedStyle(el).webkitMaskImage);
  await expect(chips).toHaveAttribute('data-more-end', 'true');
  expect(await fade()).toMatch(/linear-gradient/);

  await chips.evaluate((el) => el.scrollTo({ left: el.scrollWidth }));
  await expect(chips).not.toHaveAttribute('data-more-end', 'true');
  await expect(chips).toHaveAttribute('data-more-start', 'true');
  const last = await chips.evaluate((el) => {
    const box = el.getBoundingClientRect();
    const end = (el.lastElementChild as HTMLElement).getBoundingClientRect();
    return { right: end.right, edge: box.right };
  });
  expect(last.right, 'scrolled to its end, the last chip is whole').toBeLessThanOrEqual(last.edge + 1);
});

/** One service account, so the field can be opened without making one on the stack. */
async function serveServiceAccount(page: Page) {
  const reads: Record<string, unknown> = {
    '/api/v1/service-accounts': {
      serviceAccounts: [{ id: 'phone-layout', slug: 'phone-layout', fullName: 'Phone layout', email: 'phone-layout@example.com', isDisabled: false }],
    },
    '/api/v1/service-tokens': { tokens: [] },
    '/api/v1/service-tokens/scopes': {
      scopes: [{ name: 'kb:read', description: 'Read knowledge bases', category: 'Knowledge Base', requiresUserConsent: true }],
    },
  };
  await page.route(
    (url) => url.pathname.replace(/\/$/, '') in reads,
    (route) =>
      route.request().method() === 'GET'
        ? route.fulfill({ json: reads[new URL(route.request().url()).pathname.replace(/\/$/, '')] })
        : route.abort(),
  );
}

test('PHONELAYOUT-2: a service token\'s custom expiry keeps "days" on the line of its box', async ({ page }) => {
  await serveServiceAccount(page);
  await settled(page, '/workspace/service-accounts/');
  await page.getByRole('button', { name: 'More options' }).click();
  await page.getByRole('menuitem', { name: 'Tokens' }).click();
  await page.getByRole('button', { name: 'New token' }).click();
  await page.getByRole('button', { name: 'Custom', exact: true }).click();
  const field = page.getByRole('spinbutton', { name: 'Days until the token expires' });
  await field.scrollIntoViewIfNeeded();
  const box = await field.boundingBox();
  const unit = await page.getByText('days', { exact: true }).boundingBox();
  expect(box && unit).toBeTruthy();
  const middle = unit!.y + unit!.height / 2;
  expect(middle).toBeGreaterThanOrEqual(box!.y);
  expect(middle).toBeLessThanOrEqual(box!.y + box!.height);
  expect(unit!.x).toBeGreaterThanOrEqual(box!.x + box!.width);
});
