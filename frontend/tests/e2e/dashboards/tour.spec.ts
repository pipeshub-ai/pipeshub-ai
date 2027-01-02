/** The journeys on the real stack close an administrator's tour when it comes. One that goes while it is being closed holds nothing up. */
import { expect, test } from '@playwright/test';
import { closeTourWhenShown } from '../helpers/tour.helper';

test('a tour that fades away under the pointer does not hold up what the journey waits for', async ({ page }) => {
  await closeTourWhenShown(page);
  // Moving, as it is while it fades: nothing can press it, and then it is gone.
  await page.setContent(`
    <style>@keyframes moves { to { transform: translateX(200px) } } button { animation: moves .5s infinite alternate }</style>
    <button>Look around first</button><a href="#" hidden>Pinned</a>
    <script>setTimeout(() => { document.querySelector('button').remove(); document.querySelector('a').hidden = false; }, 300)</script>`);
  await expect(page.getByRole('link', { name: 'Pinned' })).toBeVisible();
});

test('one that stays is closed', async ({ page }) => {
  await closeTourWhenShown(page);
  await page.setContent('<button onclick="this.remove()">Look around first</button><a href="#">Pinned</a>');
  await page.getByRole('link', { name: 'Pinned' }).click();
  await expect(page.getByRole('button')).toHaveCount(0);
});
