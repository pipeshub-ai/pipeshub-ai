import type { Page } from '@playwright/test';

/**
 * A new workspace shows its administrator a tour over the page, at any moment after it was opened: closed as a person would close
 * it. It may go by itself under the pointer, as it fades; a click that waited for it to come back would use up the time of whatever
 * the journey is waiting for.
 */
export async function closeTourWhenShown(page: Page): Promise<void> {
  await page.addLocatorHandler(page.getByRole('button', { name: 'Look around first' }), (button) => button.click({ timeout: 1_000 }).catch(() => undefined));
}
