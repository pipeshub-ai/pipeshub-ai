/**
 * The composer's one Filters button on a desktop: a home of one row per kind, a drill-in view per kind with its own
 * search field, a count badge on the tune icon, and a button that never moves its neighbours. Every API is served
 * by the spec. The wider acceptance cases are in filter-c-acceptance.spec.ts; this one saves the design shots.
 */
import { expect, test, type Page } from '@playwright/test';
import { ARJUN, ask, serveComposerWorld } from './support/composer-world';
import { shoot } from './support/shots';

const SAM = { id: 'p-sam', name: 'Sam Lee', isCurrentUser: false };

async function servePeople(page: Page): Promise<void> {
  // More people than the world's two, so one list shows several rows.
  await page.route('**/api/v1/search/people*', (route) => {
    const q = (new URL(route.request().url()).searchParams.get('q') ?? '').toLowerCase();
    const all = [{ id: 'u-priya', name: 'Priya Shah', isCurrentUser: true }, ARJUN, SAM];
    const rows = q === '' ? all.slice(0, 2) : all.filter((p) => p.name.toLowerCase().split(' ').some((w) => w.startsWith(q)));
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(rows) });
  });
}

async function sendButtonX(page: Page): Promise<number> {
  const box = await page.getByRole('button', { name: 'Send message' }).first().boundingBox();
  return box?.x ?? -1;
}

test.use({ viewport: { width: 1280, height: 800 } });

test.describe('One Filters button @smoke', () => {
  test('FC: one search, grouped rows, a count badge, and a button that never moves its neighbours', async ({ page }) => {
    const world = await serveComposerWorld(page);
    await servePeople(page);
    await page.goto('/chat');
    const button = page.getByTestId('composer-filters-button');
    await expect(button).toBeVisible();
    await expect(page.getByTestId('composer-filters-badge')).toHaveCount(0);
    const sendBefore = await sendButtonX(page);
    await shoot(page, 'filter-c-closed-empty');

    await button.click();
    const panel = page.getByTestId('composer-filters-panel');
    await expect(panel).toBeVisible();
    // Home: one row per kind, each saying "Anyone" or "Any time" until it holds something, and one search field.
    const home = panel.getByTestId('composer-filter-kinds');
    await expect(home.getByRole('button', { name: 'Author: Anyone' })).toBeVisible();
    await expect(home.getByRole('button', { name: 'Last modified by: Anyone' })).toBeVisible();
    await expect(home.getByRole('button', { name: 'Date: Any time' })).toBeVisible();
    await expect(panel.getByRole('combobox')).toBeFocused();
    await expect(panel.getByRole('combobox')).toHaveAttribute('placeholder', 'Search people');
    await shoot(page, 'filter-c-open-empty');

    // The Author row opens its own view: a back arrow, the kind as its name, and a fresh focused field.
    await home.getByRole('button', { name: 'Author: Anyone' }).click();
    await expect(panel).toHaveAttribute('data-view', 'author');
    await expect(panel.getByRole('button', { name: 'Back to filters' })).toBeVisible();
    const field = panel.getByRole('combobox');
    await expect(field).toBeFocused();
    await expect(panel.getByText('Priya Shah (you)')).toBeVisible();
    await expect(field).toHaveAttribute('placeholder', 'Search people');

    // One letter: people wait for two.
    await field.fill('s');
    await expect(panel.getByText('Type at least 2 letters to find people.')).toBeVisible();
    await field.fill('');
    // The rows of the empty query, by name: keys pressed before they land would act on the previous query's rows.
    await expect(panel.getByRole('option', { name: /Priya Shah \(you\)/ })).toBeVisible();
    await expect(panel.getByRole('option', { name: /Arjun Rao/ })).toBeVisible();
    await expect(panel.getByText('Type at least 2 letters to find people.')).toHaveCount(0);

    // Tick two people with the keys; the menu stays open.
    await field.press('Enter');
    await field.press('ArrowDown');
    await field.press('Space');
    await expect(panel).toBeVisible();
    const total = 2;
    await expect(panel.getByText(`${total} selected`)).toBeVisible();
    await shoot(page, 'filter-c-open-chosen');
    // Backspace in an empty field takes the last chip off.
    await field.press('Backspace');
    await expect(panel.getByText(`${total - 1} selected`)).toBeVisible();
    await field.press('Enter');
    await expect(panel.getByText(`${total} selected`)).toBeVisible();

    // Escape steps back to home first (the rows now say who), and closes the popover from there.
    await page.keyboard.press('Escape');
    await expect(panel).toHaveAttribute('data-view', 'home');
    await expect(home.getByRole('button', { name: /^Author: .+ and 1 more$/ })).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(panel).toBeHidden();
    await expect(page.getByTestId('composer-filters-badge')).toHaveText(String(total));
    await expect(button).toHaveAccessibleName(`Filters, ${total} set`);
    // The badge sits on the icon: nothing next to the button moved.
    expect(Math.abs((await sendButtonX(page)) - sendBefore)).toBeLessThanOrEqual(0.5);
    await shoot(page, 'filter-c-closed-chosen');

    // The row above the message keeps the record of what is on, and the request carries it.
    await expect(page.getByTestId('composer-filters-row').getByRole('button', { name: /^Author is/ })).toBeVisible();
    await ask(page, 'pricing');
    await expect.poll(() => world.sent.length).toBe(1);
    const people = (world.sent[0].filters as { people?: Array<{ roles: string[]; ids: string[] }> }).people;
    expect(people?.[0].roles).toEqual(['author']);
    expect(people?.[0].ids.length).toBe(2);
  });
});
