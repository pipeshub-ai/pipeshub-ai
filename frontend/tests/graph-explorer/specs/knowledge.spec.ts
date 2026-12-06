import { expect, test } from '@playwright/test';
import { openExplorer, urlParams } from './helpers';

test.describe('knowledge tab', () => {
  test('opens on a search, not the whole organisation', async ({ page }) => {
    const { errors } = await openExplorer(page, '/?tab=knowledge');
    await expect(page.getByText('Start from something you can already open')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Find' })).toBeDisabled();
    expect(urlParams(page).get('tab')).toBe('knowledge');
    expect(errors).toEqual([]);
  });

  test('a knowledge node link keeps the tab', async ({ page }) => {
    await openExplorer(page, '/?node=record:R1&tab=knowledge');
    await expect.poll(() => urlParams(page).get('tab')).toBe('knowledge');
  });
});
