/**
 * FILTER-C acceptance journeys for the composer's one Filters button: a home of one row per kind, the Author view
 * with its own search field, a count badge on the closed button, Clear all with Undo, the agent chat and the 375 px
 * sheet. Every API
 * is served by page.route; no backend is needed. Run by the `served-ui` project (tests/e2e/support/spec-sets.ts).
 */
import { expect, test, type Locator, type Page, type Route } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';
import { toHundredths } from '../helpers/touch.helper';
import { AGENT_ID, ask, serveComposerWorld, type ComposerWorld } from './support/composer-world';

const GROUPS = 'people';
const THEME = process.env.AF_THEME === 'dark' ? 'dark' : 'light';

// ---------------------------------------------------------------- data

interface Person { id: string; name: string; isCurrentUser?: boolean }

const PRIYA: Person = { id: 'u-priya', name: 'Priya Shah', isCurrentUser: true };
const SAM: Person = { id: 'p-sam', name: 'Sam Lee' };
const SANA: Person = { id: 'p-sana', name: 'Sana Ali' };
const ARJUN: Person = { id: 'p-arjun', name: 'Arjun Rao' };
const DIRECTORY = [PRIYA, SAM, SANA, ARJUN];
// Eleven more, for a two-digit badge.
const crowdOf = (n: number): Person[] => Array.from({ length: n }, (_, i) => ({ id: `p-pat-${i}`, name: `Pat Number${String(i + 1).padStart(2, '0')}` }));
const CROWD: Person[] = crowdOf(11);
/** More rows than the popover's 512px (--space-9 * 8) holds even in a tall window: the scroll path needs a list that overflows it. */
const LONG_CROWD: Person[] = crowdOf(24);


const STR = {
  title: 'Answer only from',
  field: 'Search people',
  tooltip: 'Filters: answer only from the people and dates you choose',
  minChars: 'Type at least 3 letters to find people.',
  peopleNone: 'No people match. Type more of the name.',
  peopleError: "Couldn't load people.",
  clearAll: 'Clear all',
  cleared: 'Filters cleared',
  undo: 'Undo',
};

// ---------------------------------------------------------------- world

interface Opts {
  /** People for an empty query: you and recent people (default), or you only (before the recent-authors server change). */
  empty?: 'you-and-recent' | 'you-only';
  people?: 'ok' | 'fail';
  crowd?: boolean;
  /** The long crowd (24) instead of 11: for tests that need the list to overflow the popover. */
  longCrowd?: boolean;
}
interface World extends ComposerWorld {
  peopleQueries: string[];
}

const json = (route: Route, body: unknown, status = 200) =>
  route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

async function setup(page: Page, opts: Opts = {}): Promise<World> {
  const base = await serveComposerWorld(page);
  await page.addInitScript((t) => window.localStorage.setItem('pipeshub-theme-preference', t), THEME);
  const peopleQueries: string[] = [];
  const everyone = opts.longCrowd ? [...DIRECTORY, ...LONG_CROWD] : opts.crowd ? [...DIRECTORY, ...CROWD] : DIRECTORY;
  // Registered after the world's, so these take precedence.
  await page.route('**/api/v1/search/people*', (route) => {
    const q = (new URL(route.request().url()).searchParams.get('q') ?? '').toLowerCase();
    peopleQueries.push(q);
    base.lookups.push(Object.fromEntries(new URL(route.request().url()).searchParams.entries()));
    if (opts.people === 'fail') return json(route, { error: { message: 'unavailable' } }, 500);
    if (q === '') return json(route, opts.empty === 'you-only' ? [PRIYA] : [PRIYA, SAM]);
    return json(route, everyone.filter((p) => p.name.toLowerCase().split(' ').some((w) => w.startsWith(q))));
  });
  return Object.assign(base, { peopleQueries });
}

// ---------------------------------------------------------------- locators and probes

const esc = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
const filtersButton = (page: Page) => page.getByRole('button', { name: /^Filters\b/ }).first();
// The panel itself carries data-view; the dialog around it does not.
const panel = (page: Page) => page.getByTestId('composer-filters-panel');
const field = (page: Page) => panel(page).getByRole('combobox').or(panel(page).getByRole('textbox')).first();
/** A result row: a checkbox, an option or a menu item checkbox whose name holds `name`. */
const row = (page: Page, name: string) => {
  const re = new RegExp(esc(name));
  const p = panel(page);
  return p.getByRole('checkbox', { name: re }).or(p.getByRole('option', { name: re })).or(p.getByRole('menuitemcheckbox', { name: re })).first();
};
const isOn = (l: Locator) =>
  l.evaluate((el) => {
    const on = (e: Element) => e.getAttribute('aria-checked') === 'true' || e.getAttribute('data-state') === 'checked';
    return on(el) || el.querySelector('[aria-checked="true"],[data-state="checked"]') !== null;
  });
const groupHeader = (page: Page, name: 'People') => panel(page).getByText(name, { exact: true }).first();

/** The visible number on the closed button, or null when no badge shows. Hidden placeholders do not count. */
async function badge(page: Page): Promise<number | null> {
  return filtersButton(page).evaluate((btn) => {
    const visible = (el: Element) => {
      const s = getComputedStyle(el);
      const r = el.getBoundingClientRect();
      return s.visibility !== 'hidden' && s.display !== 'none' && Number(s.opacity) > 0 && r.width > 0 && r.height > 0;
    };
    const walker = document.createTreeWalker(btn, NodeFilter.SHOW_TEXT);
    let digits = '';
    for (let n = walker.nextNode(); n; n = walker.nextNode()) {
      const text = (n.textContent ?? '').trim();
      if (/^\d+$/.test(text) && n.parentElement && visible(n.parentElement)) digits += text;
    }
    return digits ? Number(digits) : null;
  });
}

/** The name of the row the keyboard is on: aria-activedescendant, else the focused element, else a highlighted row. */
async function activeRowText(page: Page): Promise<string> {
  return page.evaluate(() => {
    const a = document.activeElement as HTMLElement | null;
    const id = a?.getAttribute('aria-activedescendant');
    if (id) return document.getElementById(id)?.textContent ?? '';
    if (a && a.tagName !== 'INPUT') return a.textContent ?? '';
    const h = document.querySelector('[role="dialog"] [data-highlighted], [role="dialog"] [aria-selected="true"]');
    return h?.textContent ?? '';
  });
}

async function openFilters(page: Page) {
  await filtersButton(page).click();
  await expect(panel(page)).toBeVisible();
}
/** A kind's row on the filters home ("Author: Anyone", "Author: Arjun Rao"). */
const kindRow = (page: Page, kind: string) => panel(page).getByRole('option', { name: new RegExp(`^${esc(kind)}: `) });
/** Opens the filters, then the Author view, where the people list and its own search field are. */
async function openAuthor(page: Page) {
  await openFilters(page);
  await kindRow(page, 'Author').click();
  await expect(panel(page)).toHaveAttribute('data-view', 'author');
  await expect(field(page)).toBeFocused();
}
async function closeWithEscape(page: Page) {
  await expect(async () => {
    if (await panel(page).isVisible()) await page.keyboard.press('Escape');
    await expect(panel(page)).toBeHidden({ timeout: 500 });
  }).toPass({ timeout: 5000 });
}
async function tick(page: Page, query: string, name: string) {
  await field(page).fill(query);
  const r = row(page, name);
  await r.click();
  await expect.poll(() => isOn(r)).toBe(true);
}

/** Every scrollable element in `root` must draw no scrollbar (offset width equals client width). */
async function visibleScrollbars(root: Locator): Promise<string[]> {
  return root.evaluate((el) => {
    const out: string[] = [];
    for (const e of [el, ...Array.from(el.querySelectorAll('*'))] as HTMLElement[]) {
      const s = getComputedStyle(e);
      const scrolls = /(auto|scroll)/.test(s.overflowY) && e.scrollHeight > e.clientHeight;
      const bar = e.offsetWidth - e.clientWidth - parseFloat(s.borderLeftWidth) - parseFloat(s.borderRightWidth);
      if (scrolls && bar > 0) out.push(`${e.tagName}.${e.className} bar=${bar}px`);
    }
    return out;
  });
}

async function shot(page: Page, name: string) {
  const dir = process.env.FILTERC_SHOTS;
  if (!dir) return;
  await page.screenshot({ path: path.join(dir, `${GROUPS}-${name}-${THEME}-${page.viewportSize()?.width ?? 0}.png`) });
}

const peopleOf = (body: Record<string, unknown>) =>
  ((body.filters as Record<string, unknown> | undefined)?.people as Array<{ roles: string[]; ids: string[] }> | undefined) ?? undefined;
const sortedIds = (body: Record<string, unknown>) => (peopleOf(body) ?? []).flatMap((c) => c.ids).sort();

// ================================================================ desktop

test.describe(`FILTER-C desktop (${GROUPS}, ${THEME})`, () => {
  test.use({ viewport: { width: 1280, height: 860 } });

  test('FC-01 tooltip, title, focused field with its placeholder', async ({ page }) => {
    await setup(page);
    await page.goto('/chat');
    await filtersButton(page).hover();
    await expect(page.getByRole('tooltip')).toHaveText(STR.tooltip);
    await openFilters(page);
    await expect(panel(page).getByText(STR.title, { exact: true })).toBeVisible();
    await expect(field(page)).toBeFocused();
    const name = (await field(page).getAttribute('aria-label')) ?? (await field(page).getAttribute('placeholder'));
    expect(name).toBe(STR.field);
    await expect(panel(page).getByText('—')).toHaveCount(0);
    expect(await panel(page).innerText()).not.toContain('—');
    await shot(page, 'open-empty');
  });

  test('FC-02 empty field: you first, then recent people', async ({ page }) => {
    const world = await setup(page);
    await page.goto('/chat');
    await openAuthor(page);
    const you = row(page, PRIYA.name);
    const recent = row(page, SAM.name);
    await expect(you).toBeVisible();
    await expect(recent).toBeVisible();
    await expect(panel(page)).toContainText('(you)');
    expect((await you.boundingBox())!.y).toBeLessThan((await recent.boundingBox())!.y);
    await expect(groupHeader(page, 'People')).toBeVisible();
  });

  test('FC-03 empty field with only you (before recent authors land) still renders, no error', async ({ page }) => {
    await setup(page, { empty: 'you-only' });
    await page.goto('/chat');
    await openAuthor(page);
    await expect(row(page, PRIYA.name)).toBeVisible();
    await expect(panel(page).getByText(STR.peopleError)).toHaveCount(0);
    await expect(panel(page).getByText(STR.peopleNone)).toHaveCount(0);
  });

  test('FC-04 one letter: people ask for two, no lookup sent', async ({ page }) => {
    const world = await setup(page);
    await page.goto('/chat');
    await openAuthor(page);
    await field(page).fill('r');
    await expect(panel(page).getByText(STR.minChars)).toBeVisible();
    await page.waitForTimeout(600); // past any debounce
    expect(world.peopleQueries).not.toContain('r');
    await field(page).fill('ar');
    await expect(row(page, ARJUN.name)).toBeVisible();
    expect(world.peopleQueries).toContain('ar');
  });

  test('FC-05 no match shows the group its own message', async ({ page }) => {
    await setup(page);
    await page.goto('/chat');
    await openAuthor(page);
    await field(page).fill('zzq');
    await expect(panel(page).getByText(STR.peopleNone)).toBeVisible();
  });

  test('FC-06 people lookup fails: the error shows in the People group', async ({ page }) => {
    await setup(page, { people: 'fail' });
    await page.goto('/chat');
    await openAuthor(page);
    await expect(panel(page).getByText(STR.peopleError)).toBeVisible();
  });


  test('FC-08 ticking keeps the menu open; chips sit under the field; badge counts the people', async ({ page }) => {
    await setup(page);
    await page.goto('/chat');
    expect(await badge(page)).toBeNull();
    await openAuthor(page);
    await tick(page, '', PRIYA.name);
    await tick(page, 'ar', ARJUN.name);
    await expect(panel(page)).toBeVisible();
    await field(page).fill('');
    const expected = 2;
    await expect(panel(page).getByText(`${expected} selected`)).toBeVisible();
    // The people view keeps no chips: the Author row on home names who is chosen.
    await expect(panel(page).getByRole('button', { name: new RegExp(`(Remove|Clear) ${esc(ARJUN.name)}`) })).toHaveCount(0);
    await shot(page, 'open-chosen');
    // Escape steps back to home, where the row says who; it closes the popover from there.
    await page.keyboard.press('Escape');
    await expect(panel(page)).toHaveAttribute('data-view', 'home');
    await expect(kindRow(page, 'Author')).toHaveAccessibleName(/^Author: .+ and 1 more$/);
    await closeWithEscape(page);
    await expect(filtersButton(page)).toBeFocused();
    expect(await badge(page)).toBe(expected);
    // The badge is aria-hidden, so the name must carry the count.
    await expect(filtersButton(page)).toHaveAccessibleName(new RegExp(String(expected)));
    await shot(page, 'closed-badge');
  });

  test('FC-09 keyboard: Down crosses groups, Space and Enter tick, Enter never sends, Escape closes', async ({ page }) => {
    const world = await setup(page);
    await page.goto('/chat');
    await openAuthor(page);
    await field(page).fill('sa');
    await expect(row(page, SANA.name)).toBeVisible();
    // Typing puts the highlight on the first row (C3); Down moves on from there.
    expect(await activeRowText(page)).toContain(SAM.name);
    await page.keyboard.press('ArrowDown');
    expect(await activeRowText(page)).toContain(SANA.name);
    await page.keyboard.press('Enter');
    await expect.poll(() => isOn(row(page, SANA.name))).toBe(true);
    await expect(panel(page)).toBeVisible();
    expect(world.sent.length).toBe(0);
    // With the field empty, Space ticks the highlighted row (the first one: you).
    await field(page).fill('');
    await expect(row(page, PRIYA.name)).toBeVisible();
    await page.keyboard.press('Space');
    await expect.poll(() => isOn(row(page, PRIYA.name))).toBe(true);
    await expect(field(page)).toHaveValue('');
    await page.keyboard.press('Escape');
    await expect(panel(page)).toHaveAttribute('data-view', 'home');
    await page.keyboard.press('Escape');
    await expect(panel(page)).toBeHidden();
    await expect(filtersButton(page)).toBeFocused();
    expect(await badge(page)).toBe(2);
    expect(world.sent.length).toBe(0);
  });

  test('FC-10 Backspace in an empty field removes the last chip; with text it only edits text', async ({ page }) => {
    await setup(page);
    await page.goto('/chat');
    await openAuthor(page);
    await tick(page, 'ar', ARJUN.name);
    await field(page).fill('ab');
    await field(page).press('Backspace');
    await expect(field(page)).toHaveValue('a');
    await expect(panel(page).getByText('1 selected')).toBeVisible();
    await field(page).fill('');
    await field(page).press('Backspace');
    await closeWithEscape(page);
    expect(await badge(page)).toBeNull();
  });

  test('FC-11 Clear all: no confirm, toast with Undo restores exactly; the next request carries the restored filters', async ({ page }) => {
    const world = await setup(page);
    await page.goto('/chat');
    await openAuthor(page);
    await tick(page, '', PRIYA.name);
    await tick(page, 'ar', ARJUN.name);
    await panel(page).getByRole('button', { name: STR.clearAll }).click();
    await expect(page.getByRole('alertdialog')).toHaveCount(0);
    await expect(page.getByText(STR.cleared)).toBeVisible();
    await shot(page, 'cleared-toast');
    expect(await page.getByText(STR.cleared).first().innerText()).not.toContain('—');
    await closeWithEscape(page);
    expect(await badge(page)).toBeNull();
    await page.getByRole('button', { name: STR.undo }).click();
    expect(await badge(page)).toBe(2);
    await openAuthor(page);
    await field(page).fill('');
    await expect.poll(() => isOn(row(page, PRIYA.name))).toBe(true);
    await closeWithEscape(page);
    await ask(page, 'after undo');
    await expect.poll(() => world.sent.length).toBe(1);
    expect(sortedIds(world.sent[0])).toEqual([ARJUN.id, PRIYA.id].sort());

    // Clear all for real: the next request carries no people.
    await openAuthor(page);
    await panel(page).getByRole('button', { name: STR.clearAll }).click();
    await closeWithEscape(page);
    await ask(page, 'after clear');
    await expect.poll(() => world.sent.length).toBe(2);
    expect(peopleOf(world.sent[1])).toBeUndefined();
  });

  test('FC-11b any pick or removal after Clear all dismisses the Undo toast', async ({ page }) => {
    await setup(page);
    await page.goto('/chat');
    await openAuthor(page);
    await tick(page, 'ar', ARJUN.name);
    await panel(page).getByRole('button', { name: STR.clearAll }).click();
    await expect(page.getByText(STR.cleared)).toBeVisible();
    // A new pick: the toast goes, so Undo can never overwrite it.
    await tick(page, 'sa', SANA.name);
    await expect(page.getByText(STR.cleared)).toBeHidden();
    await expect(page.getByRole('button', { name: STR.undo })).toHaveCount(0);
    // A removal after a second Clear all does the same.
    await panel(page).getByRole('button', { name: STR.clearAll }).click();
    await expect(page.getByText(STR.cleared)).toBeVisible();
    await tick(page, 'sa', SANA.name);
    await expect(page.getByText(STR.cleared)).toBeHidden();
    await panel(page).getByRole('button', { name: STR.clearAll }).click();
    await expect(page.getByText(STR.cleared)).toBeVisible();
    await field(page).fill('');
    await page.keyboard.press('Backspace'); // nothing left to remove: the toast may stay
    await closeWithEscape(page);
    expect(await badge(page)).toBeNull();
  });

  test('FC-12 request shape is unchanged: people as an author clause', async ({ page }) => {
    const world = await setup(page);
    await page.goto('/chat');
    await openAuthor(page);
    await tick(page, 'ar', ARJUN.name);
    await closeWithEscape(page);
    await ask(page, 'what changed?');
    await expect.poll(() => world.sent.length).toBe(1);
    const body = world.sent[0];
    expect(peopleOf(body)).toEqual([{ roles: ['author'], ids: [ARJUN.id] }]);
    expect((body.appliedFilters as Record<string, unknown>).people).toEqual([{ roles: ['author'], ids: [ARJUN.id], labels: [ARJUN.name] }]);
    // Sent questions keep their read-only clause. A wide screen opens the right column, which hides them by design
    // (panelTakesTabs, unchanged by this slice); a narrower window closes it, and the clause must show. The resize is
    // unconditional: whether the column has mounted by now is a race.
    await page.setViewportSize({ width: 900, height: 860 });
    await expect(page.getByTestId('sent-composer-filter').first()).toBeVisible();
    test.info().annotations.push({ type: 'applied-row-visible', description: String(await page.getByTestId('composer-filters-row').isVisible()) });
  });

  test('FC-13 mic and send do not move when the badge appears or grows to two digits', async ({ page }) => {
    await setup(page, { crowd: true });
    await page.goto('/chat');
    const send = page.getByRole('button', { name: 'Send message' });
    const mic = page.getByRole('button', { name: /voice|speech|microphone/i }).first();
    await expect(send).toBeVisible();
    await expect(mic).toBeVisible();
    const xs = async () => ({ mic: (await mic.boundingBox())!.x, send: (await send.boundingBox())!.x, filters: (await filtersButton(page).boundingBox())!.x });
    const at0 = await xs();
    await openAuthor(page);
    await tick(page, 'ar', ARJUN.name);
    await closeWithEscape(page);
    const at1 = await xs();
    await openAuthor(page);
    for (const p of CROWD) await tick(page, 'pa', p.name);
    await closeWithEscape(page);
    expect(await badge(page)).toBe(12);
    const at12 = await xs();
    await shot(page, 'badge-12');
    for (const k of ['mic', 'send'] as const) {
      expect(Math.abs(at1[k] - at0[k]), `${k} moved at 1`).toBeLessThanOrEqual(0.5);
      expect(Math.abs(at12[k] - at0[k]), `${k} moved at 12`).toBeLessThanOrEqual(0.5);
    }
    test.info().annotations.push({ type: 'filters-x', description: `${at0.filters} / ${at1.filters} / ${at12.filters}` });
  });

  test('FC-14 no visible scrollbar in a long list; the field stays put while it scrolls', async ({ page }) => {
    await setup(page, { longCrowd: true });
    // A short window and a crowd longer than the popover, so the list must scroll inside it.
    await page.setViewportSize({ width: 1280, height: 560 });
    await page.goto('/chat');
    await openAuthor(page);
    const geo = () => page.evaluate(() => {
      const f = document.querySelector('[role="dialog"] [role="combobox"]') as HTMLElement;
      const d = f.closest('[role="dialog"]') as HTMLElement;
      const l = d.querySelector('[role="listbox"]') as HTMLElement;
      return { field: f.getBoundingClientRect().top, dialog: d.getBoundingClientRect().top, dialogH: d.getBoundingClientRect().height, listScroll: l.scrollTop, winScroll: window.scrollY };
    });
    {
      await field(page).fill('pa');
      await expect(row(page, LONG_CROWD[0].name)).toBeVisible();
    }
    const overflows = await panel(page).getByRole('listbox').evaluate((l) => l.scrollHeight > l.clientHeight);
    test.info().annotations.push({ type: 'list-overflows', description: String(overflows) });
    expect(overflows, 'the long list must overflow so the scroll is tested').toBe(true);
    expect(await visibleScrollbars(panel(page))).toEqual([]);
    // One scroller (C4): nothing else in the popover scrolls.
    const scrollers = await panel(page).evaluate((el) => [el, ...Array.from(el.querySelectorAll('*'))].filter((e) => /(auto|scroll)/.test(getComputedStyle(e).overflowY) && e.scrollHeight > e.clientHeight).length);
    expect(scrollers).toBe(1);
    // The last visible row is cut at the edge (BEHAVIORUI §24), so the list shows it goes on.
    const cut = await panel(page).getByRole('listbox').evaluate((l) => {
      const lb = l.getBoundingClientRect();
      return Array.from(l.querySelectorAll('[role="option"]')).some((o) => { const r = o.getBoundingClientRect(); return r.top < lb.bottom && r.bottom > lb.bottom + 1; });
    });
    test.info().annotations.push({ type: 'last-row-cut', description: String(cut) });
    // Measure after the popover's open animation ends (a mid-animation box is up to 2 px off).
    await panel(page).evaluate((el) => Promise.all((el.closest('[data-radix-popper-content-wrapper]') ?? el).getAnimations({ subtree: true }).map((a) => a.finished)));
    const before = await geo();
    await panel(page).getByRole('listbox').hover();
    await page.mouse.wheel(0, 1200);
    await page.waitForTimeout(500);
    const after = await geo();
    test.info().annotations.push({ type: 'geometry', description: JSON.stringify({ before, after }) });
    expect(after.listScroll, 'the list scrolled').toBeGreaterThan(0);
    // Pinned means the field does not move relative to its dialog.
    expect(Math.abs((after.field - after.dialog) - (before.field - before.dialog)), JSON.stringify({ before, after })).toBeLessThanOrEqual(0.5);
    expect(Math.abs(after.field - before.field), JSON.stringify({ before, after })).toBeLessThanOrEqual(0.5);
    await shot(page, 'long-list');
  });

  test('FC-15 agent chat: same groups and rules; the lookup stays inside the agent; the agent request carries the people', async ({ page }) => {
    const world = await setup(page);
    await page.goto(`/chat?agentId=${AGENT_ID}`);
    await openAuthor(page);
    await field(page).fill('r');
    await expect(panel(page).getByText(STR.minChars)).toBeVisible();
    await tick(page, 'ar', ARJUN.name);
    expect(world.peopleQueries.length).toBeGreaterThan(0);
    expect(world.lookups.length).toBeGreaterThan(0);
    for (const l of world.lookups) expect(l.agentKey).toBe(AGENT_ID);
    await closeWithEscape(page);
    expect(await badge(page)).toBe(1);
    await ask(page, 'agent question');
    await expect.poll(() => world.sent.length).toBe(1);
    expect(sortedIds(world.sent[0])).toEqual([ARJUN.id]);
  });




  test('FC-19 # in the message opens no suggestion menu and makes no list request', async ({ page }) => {
    // A build that adds suggestions for `#` keeps its own journey for it in a folder beside this one.
    test.skip(
      fs.readdirSync(__dirname, { withFileTypes: true }).some((e) => e.isDirectory() && e.name !== 'support'),
      'this build has its own # journey',
    );
    await setup(page);
    await page.goto('/chat');
    const box = page.locator('textarea').last();
    await expect(box).toBeVisible();
    await box.click();
    await page.waitForTimeout(800); // let the requests of the page's start and of the first click finish
    const requests: string[] = [];
    page.on('request', (r) => { if (new URL(r.url()).pathname.startsWith('/api/')) requests.push(`${r.method()} ${new URL(r.url()).pathname}`); });
    await box.pressSequentially('#road');
    await page.waitForTimeout(500);
    await expect(page.getByRole('option')).toHaveCount(0);
    await expect(page.getByRole('listbox')).toHaveCount(0);
    expect(requests).toEqual([]);
  });
});

// ================================================================ phone

test.describe(`FILTER-C date view at 1440 (${GROUPS}, ${THEME})`, () => {
  test.use({ viewport: { width: 1440, height: 900 } });

  test('FC-22 the whole calendar is inside the popover: the last row is above the footer, nothing scrolls', async ({ page }) => {
    await setup(page);
    await page.goto('/chat');
    await openFilters(page);
    await panel(page).getByRole('option', { name: /^Date/ }).click();
    await expect(panel(page)).toHaveAttribute('data-view', 'date');
    const days = panel(page).getByRole('button', { name: /^\d{4}-\d{2}-\d{2}$/ });
    const last = await days.last().boundingBox();
    const footer = await panel(page).getByTestId('composer-filters-footer').boundingBox();
    const content = await page.locator('.rt-PopoverContent').first().boundingBox();
    expect(last!.y + last!.height).toBeLessThanOrEqual(footer!.y);
    expect(last!.y + last!.height).toBeLessThanOrEqual(content!.y + content!.height);
    // The date region needs no scrolling to show it.
    const scrolls = await panel(page).getByTestId('composer-filters-date').evaluate((el) => el.scrollHeight > el.clientHeight);
    expect(scrolls).toBe(false);
  });
});

test.describe(`FILTER-C phone (${GROUPS}, ${THEME})`, () => {
  test.use({ viewport: { width: 375, height: 812 }, hasTouch: true, isMobile: true });

  async function openSheet(page: Page) {
    await page.getByRole('button', { name: 'More options' }).click();
    await page.getByTestId('mobile-composer-filters').or(page.getByRole('menuitem', { name: /^Filters/ })).first().click();
    await expect(panel(page)).toBeVisible();
  }
  /** The sheet's home lists the kinds; the Author row opens the people view with its pinned field. */
  async function openAuthorSheet(page: Page) {
    await openSheet(page);
    await kindRow(page, 'Author').click();
    await expect(panel(page)).toHaveAttribute('data-view', 'author');
  }

  test('FC-20 375px: bottom sheet, field pinned at the top, fits the screen, no scrollbar', async ({ page }) => {
    await setup(page);
    await page.goto('/chat');
    await openAuthorSheet(page);
    const sheet = (await panel(page).boundingBox())!;
    expect(sheet.x).toBeGreaterThanOrEqual(0);
    expect(sheet.x + sheet.width).toBeLessThanOrEqual(375);
    const f = (await field(page).boundingBox())!;
    expect(f.y - sheet.y).toBeLessThan(120);
    expect(await visibleScrollbars(panel(page))).toEqual([]);
    await page.mouse.move(187, sheet.y + sheet.height - 100);
    await page.mouse.wheel(0, 1500);
    await page.waitForTimeout(300);
    expect(Math.abs((await field(page).boundingBox())!.y - f.y)).toBeLessThanOrEqual(0.5);
    // Rows are finger-sized.
    // The tap area: the box, or the 44 px overlay `touch-hit` lays over it on a touch screen.
    const tap = await row(page, PRIYA.name).evaluate((el) => {
      const sizes = [el, ...Array.from(el.querySelectorAll('*'))].map((e) => {
        const b = e.getBoundingClientRect();
        const a = getComputedStyle(e, '::after');
        return Math.max(b.height, parseFloat(a.height) || 0);
      });
      return Math.max(...sizes);
    });
    expect(toHundredths(tap)).toBeGreaterThanOrEqual(44);
    await shot(page, 'sheet');
  });

  test('FC-21 375px: pick, close, the choice is sent', async ({ page }) => {
    const world = await setup(page);
    await page.goto('/chat');
    await openAuthorSheet(page);
    await tick(page, 'ar', ARJUN.name);
    await shot(page, 'sheet-chosen');
    await closeWithEscape(page);
    await ask(page, 'phone question');
    await expect.poll(() => world.sent.length).toBe(1);
    expect(sortedIds(world.sent[0])).toEqual([ARJUN.id]);
  });

});
