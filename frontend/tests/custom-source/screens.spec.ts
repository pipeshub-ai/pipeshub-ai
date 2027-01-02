import { expect, test, type Page, type Locator } from '@playwright/test';
import { capture, expectWithinWindow, SECRET, source, stub, VIEWPORTS } from './stub';

const SOURCE_PAGE = '/workspace/connectors/team/?connectorType=Custom+Source';

// The directory is asked only for ids that look like its own.
const ADA = 'a'.repeat(24);
const GONE = 'b'.repeat(24);
// Noon, so that no time zone moves a date to its neighbour.
const MADE = Date.UTC(2026, 10, 3, 12);
const FACE = `data:image/svg+xml,${encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24"><circle cx="12" cy="12" r="12" fill="teal"/></svg>')}`;
// Longer than the room beside the badges even on a laptop.
const LONG = 'Customer support conversations exported every night from the regional help desks, with the attachments and the notes that agents add to them afterwards';
const used = [{ clientId: 'cl_7Qd2', createdAt: '2026-12-20T09:00:00Z', lastUsedAt: '2026-12-23T12:00:00Z' }];
const counts = (total: number, indexed: number, indexing: number, failed: number) => ({ total, indexed, indexing, failed, indexingStatus: {} });
const made = (over: Record<string, unknown>) => source({ createdBy: ADA, createdAtTimestamp: MADE, ...over });

/** The ancestors that cut the focus outline of whatever has the keyboard. */
const outlineCutBy = (page: Page) =>
  page.evaluate(() => {
    const el = document.activeElement as HTMLElement;
    const own = getComputedStyle(el);
    const grow = Math.max(0, parseFloat(own.outlineWidth) + parseFloat(own.outlineOffset));
    const box = el.getBoundingClientRect();
    const cut: string[] = [];
    for (let up = el.parentElement; up && up !== document.body; up = up.parentElement) {
      const style = getComputedStyle(up);
      if (style.overflowX === 'visible' && style.overflowY === 'visible') continue;
      const edge = up.getBoundingClientRect();
      if (box.left - grow < edge.left || box.top - grow < edge.top || box.right + grow > edge.right || box.bottom + grow > edge.bottom) {
        cut.push(`${up.tagName} ${up.className}`);
      }
    }
    return cut;
  });

/** A name too long for its row ends with an ellipsis. */
const expectEllipsis = async (name: Locator) =>
  expect(await name.evaluate((el) => [getComputedStyle(el).textOverflow, el.scrollWidth > el.clientWidth])).toEqual(['ellipsis', true]);

/** One of each state a card can be in. */
const severalSources = () => ({
  sources: [
    made({}),
    made({ _key: 'paused', name: LONG, isActive: false }),
    made({ _key: 'bare', name: 'Wiki pages' }),
    made({ _key: 'going', name: 'Old archive', status: 'DELETING' }),
    made({ _key: 'orphan', name: 'Field reports', createdBy: GONE }),
  ],
  people: { [ADA]: { fullName: 'Ada Admin', profilePicture: FACE } },
  perSource: {
    'src-1': { credentials: used, recordCounts: counts(38, 38, 0, 0) },
    paused: { credentials: used, recordCounts: counts(12, 9, 0, 3) },
    bare: { credentials: [], recordCounts: counts(0, 0, 0, 0) },
    orphan: { credentials: [{ ...used[0], lastUsedAt: null }], recordCounts: counts(7, 2, 5, 0) },
  },
});

/** Whether the reader can see where the keyboard is. */
const focusShows = (page: Page) =>
  page.evaluate(() => {
    const style = getComputedStyle(document.activeElement!);
    return (style.outlineStyle !== 'none' && parseFloat(style.outlineWidth) > 0) || style.boxShadow !== 'none';
  });

for (const theme of ['light', 'dark'] as const) {
  for (const [device, viewport] of Object.entries(VIEWPORTS)) {
    test.describe(`${theme}, ${device}`, () => {
      test.use({ viewport, colorScheme: theme });
      const shot = (page: Page, name: string) => capture(page, `${name}-${device}-${theme}`);

      test('create a source, take its secret once, and nothing keeps it', async ({ page }) => {
        const logged: string[] = [];
        page.on('console', (message) => logged.push(message.text()));
        const server = await stub(page, { sources: [] });

        await page.goto(SOURCE_PAGE);
        await expect(page.getByText('No custom sources yet')).toBeVisible();
        await expect(page.locator('html')).toHaveClass(new RegExp(theme));
        await shot(page, '1-empty');

        await page.getByRole('button', { name: 'New source' }).click();
        await page.getByLabel('Name').fill('Ticket notes');
        await shot(page, '2-create');
        await page.getByRole('button', { name: 'Create source' }).click();

        await page.getByRole('button', { name: 'Create credential' }).click();
        const dialog = page.getByRole('dialog');
        await expect(dialog.getByText(SECRET)).toBeVisible();
        await shot(page, '3-secret');
        await page.keyboard.press('Escape');
        await expect(dialog).toBeVisible();
        await dialog.getByRole('button', { name: "I've saved the secret" }).click();
        await expect(dialog).toBeHidden();

        const kept = await page.evaluate(() =>
          [document.documentElement.outerHTML, location.href, JSON.stringify({ ...localStorage }), JSON.stringify({ ...sessionStorage }), document.cookie, JSON.stringify(history.state)].join('\n'),
        );
        expect(kept).not.toContain(SECRET);
        expect([...server.urls, ...logged].join('\n')).not.toContain(SECRET);
        expect(server.writes).toContain('POST /api/v1/connectors/src-2/ingest-admin/credentials');

        await page.reload();
        await expect(page.getByRole('button', { name: 'Renew' })).toBeVisible();
        expect(await page.content()).not.toContain(SECRET);
      });

      test('status, problems, people on hold, pause, credential and removal', async ({ page }) => {
        const server = await stub(page, {
          credentials: [{ clientId: 'cl_7Qd2', createdAt: '2026-12-23T09:00:00Z', lastUsedAt: null }],
        });
        await page.goto(`${SOURCE_PAGE}&sourceId=src-1`);

        await expect(page.getByText('Indexing is falling behind: 360 records are waiting.')).toBeVisible();
        await expect(page.getByText('The file could not be read.')).toBeVisible();
        await expect(page.getByText('Needs confirmation', { exact: true })).toBeVisible();
        await shot(page, '4-source');
        for (const text of ['Waiting or indexing', 'omar@example.com', 'Needs confirmation']) await expectWithinWindow(page, text);

        await page.getByRole('button', { name: 'Confirm dana.with.a.rather.long.address@example.com' }).click();
        await shot(page, '5-confirm-person');
        await page.getByRole('alertdialog').getByRole('button', { name: 'Confirm' }).click();
        await expect(page.getByRole('alertdialog')).toBeHidden();

        server.closed = 'restore';
        await page.reload();
        const closed = page.getByText('PipesHub was restored from a backup.');
        await closed.scrollIntoViewIfNeeded();
        await expect(closed).toContainText('ask the person who runs your PipesHub server to reopen it');
        await expect(page.getByRole('button', { name: 'Reopen source' })).toHaveCount(0);
        await shot(page, '5b-closed-after-restore');

        await page.getByRole('button', { name: 'Pause' }).click();
        await expect(page.getByRole('button', { name: 'Resume' })).toBeVisible();
        const paused = page.getByText('refuses new content');
        await expect(paused).toBeVisible();
        await expect(page.getByText('stays readable')).toHaveCount(0);
        expect((await closed.boundingBox())!.y, 'closed comes before paused').toBeLessThan((await paused.boundingBox())!.y);
        await shot(page, '5c-paused-and-closed');
        await page.getByRole('button', { name: 'Resume' }).click();
        await expect(page.getByRole('button', { name: 'Pause' })).toBeVisible();

        server.closed = false;
        await page.reload();
        await expect(page.getByText('Needs confirmation', { exact: true })).toBeVisible();
        await expect(closed).toHaveCount(0);

        await page.getByRole('button', { name: 'Revoke' }).click();
        await shot(page, '6-revoke');
        await page.getByRole('alertdialog').getByRole('button', { name: 'Revoke' }).click();
        await expect(page.getByRole('button', { name: 'Create credential' })).toBeVisible();

        await page.getByRole('button', { name: 'Remove source' }).click();
        await shot(page, '7-remove');
        await page.getByRole('alertdialog').getByRole('button', { name: 'Remove source' }).click();
        await expect(page.getByText('No custom sources yet')).toBeVisible();

        expect(server.writes).toEqual(
          expect.arrayContaining([
            'POST /api/v1/connectors/src-1/ingest-admin/held-emails/confirm',
            'POST /api/v1/connectors/src-1/toggle',
            'DELETE /api/v1/connectors/src-1/ingest-admin/credentials/cl_7Qd2',
            'DELETE /api/v1/connectors/src-1',
          ]),
        );
      });

      test('a full sync waits for a decision, and one that failed is said', async ({ page }) => {
        const server = await stub(page, { fullSync: 'held' });
        await page.goto(`${SOURCE_PAGE}&sourceId=src-1`);
        const held = page.getByTestId('custom-source-held-sync');
        await expect(held).toContainText('A full sync is waiting for you');
        await held.scrollIntoViewIfNeeded();
        await shot(page, '8-held-sync');
        await held.getByRole('button', { name: 'Approve removal' }).click();
        const question = page.getByRole('alertdialog');
        await expect(question).toBeVisible();
        await shot(page, '8b-approve-removal');
        await question.getByRole('button', { name: 'Approve removal' }).click();
        await expect(held).toHaveCount(0);
        expect(server.writes).toContain('POST /api/v1/connectors/src-1/ingest-admin/full-sync/h-1/decision');

        server.fullSync = 'failed';
        await page.reload();
        const failed = page.getByTestId('custom-source-failed-sync');
        await expect(failed).toBeVisible();
        await failed.scrollIntoViewIfNeeded();
        await shot(page, '8c-failed-sync');
      });

      test('the keyboard goes through one source from top to bottom, and into a question', async ({ page }) => {
        await stub(page, { closed: 'restore', credentials: [{ clientId: 'cl_7Qd2', createdAt: '2026-12-23T09:00:00Z', lastUsedAt: null }] });
        await page.goto(`${SOURCE_PAGE}&sourceId=src-1`);
        await expect(page.getByRole('button', { name: 'Revoke' })).toBeVisible();
        await expect(page.getByText('Needs confirmation', { exact: true })).toBeVisible();

        const seen: string[] = [];
        for (let i = 0; i < 80; i += 1) {
          await page.keyboard.press('Tab');
          seen.push(await page.evaluate(() => (document.activeElement?.getAttribute('aria-label') || document.activeElement?.textContent || '').trim()));
        }
        const order = ['Pause', 'Remove source', 'Renew', 'Revoke', 'Refresh', 'Confirm dana.with.a.rather.long.address@example.com'];
        const at = order.map((name) => seen.indexOf(name));
        expect(at.every((i) => i >= 0), seen.join(' | ')).toBe(true);
        expect([...at].sort((a, b) => a - b), seen.join(' | ')).toEqual(at);
        const note = (await page.getByText('PipesHub was restored from a backup.').boundingBox())!;
        const under = async (name: string) => (await page.getByRole('button', { name }).boundingBox())!.y;
        expect(note.y).toBeGreaterThan(await under('Remove source'));
        expect(note.y).toBeLessThan(await under('Renew'));

        await page.getByRole('button', { name: 'Revoke' }).press('Enter');
        const question = page.getByRole('alertdialog');
        await expect(question).toBeVisible();
        for (let i = 0; i < 4; i += 1) {
          await page.keyboard.press('Tab');
          expect(await question.evaluate((el) => el.contains(document.activeElement))).toBe(true);
        }
        await page.keyboard.press('Escape');
        await expect(question).toBeHidden();
      });

      // German has the longest words of the languages for this question.
      for (const [locale, last] of [['en-US', "You can't undo this."], ['de-DE', 'Dies lässt sich nicht rückgängig machen.']]) {
        test(`a question about a very long address stays on the screen, buttons and all, in ${locale}`, async ({ page }) => {
          const email = 'maximiliana.featherstonehaughvanderbiltwellington@subsidiary.example.com';
          // The store the language menu writes; it decides over what i18next would detect.
          await page.addInitScript(
            (language) => window.localStorage.setItem('pipeshub-lang-state', JSON.stringify({ state: { language }, version: 0 })),
            locale,
          );
          await stub(page, { heldEmail: email });
          await page.goto(`${SOURCE_PAGE}&sourceId=src-1`);
          await page.getByRole('button', { name: email }).click();
          const question = page.getByRole('alertdialog');
          await expect(question).toContainText(email);
          await expect(question).toHaveAccessibleDescription(new RegExp(email));
          await expect(question).toContainText(last);
          await shot(page, `5d-confirm-long-address${locale === 'en-US' ? '' : '-de'}`);
          const buttons = question.getByRole('button');
          await expect(buttons).toHaveCount(2);
          const edges: number[] = [];
          for (const part of [question, buttons.nth(0), buttons.nth(1)]) {
            const box = (await part.boundingBox())!;
            expect(box.x).toBeGreaterThanOrEqual(0);
            expect(box.x + box.width).toBeLessThanOrEqual(viewport.width);
            edges.push(Math.round(box.x + box.width));
          }
          console.log(`long address, ${locale} ${theme}: right edges of the dialog and its buttons ${edges.join(', ')} of ${viewport.width} px`);
          expect(await question.evaluate((el) => el.scrollWidth - el.clientWidth), 'the text runs out of the dialog').toBeLessThanOrEqual(0);
        });
      }

      test('a confirmation the server cannot take yet is said as still being checked', async ({ page }) => {
        await stub(page, { confirmResult: 'checking' });
        await page.goto(`${SOURCE_PAGE}&sourceId=src-1`);
        await page.getByRole('button', { name: 'Confirm dana.with.a.rather.long.address@example.com' }).click();
        await page.getByRole('alertdialog').getByRole('button', { name: 'Confirm' }).click();
        await expect(page.getByText('still being checked')).toBeVisible();
        await shot(page, '5e-still-being-checked');
      });

      test('a source closed for another reason says what to do, and nothing once it is open', async ({ page }) => {
        const server = await stub(page, { closed: 'retention' });
        await page.goto(`${SOURCE_PAGE}&sourceId=src-1`);
        await expect(page.getByText('Source closed')).toBeVisible();
        await expect(page.getByText('This source stays closed to readers until your program has sent everything again.')).toBeVisible();
        await expect(page.getByRole('button', { name: 'Reopen source' })).toHaveCount(0);
        await shot(page, '8-closed');

        server.closed = false;
        await page.reload();
        await expect(page.getByText('Needs confirmation', { exact: true })).toBeVisible();
        await expect(page.getByText('Source closed')).toHaveCount(0);
        await expect(page.getByText('After a restore')).toHaveCount(0);
      });

      test('from the connectors page to a first source, through its card', async ({ page }) => {
        const server = await stub(page, { sources: [] });
        await page.goto('/workspace/connectors/team/');
        const card = page.getByTestId('connector-card-Custom Source');
        await expect(card).toContainText('Custom sources');
        await shot(page, '9-connectors-first');

        await card.getByRole('button').click();
        await page.getByLabel('Name').fill('Ticket notes');
        await page.getByRole('button', { name: 'Create source' }).click();
        await expect(page.getByRole('button', { name: 'Create credential' })).toBeVisible();
        expect(server.writes).toContain('POST /api/v1/connectors');
      });

      test('with sources, the card opens the list of them', async ({ page }) => {
        await stub(page);
        await page.goto('/workspace/connectors/team/');
        const card = page.getByTestId('connector-card-Custom Source');
        await expect(card).toBeVisible();
        await shot(page, '9-connectors');
        // With the keyboard alone, too.
        await card.getByRole('button', { name: 'Custom sources: 1 active instance' }).focus();
        await page.keyboard.press('Enter');
        await expect(page.getByText('CRM notes')).toBeVisible();
      });

      test('several sources: each card says its state, who made it, and what it holds', async ({ page }) => {
        await stub(page, severalSources());
        await page.goto(SOURCE_PAGE);
        const card = (id: string) => page.getByTestId(`custom-source-card-${id}`);
        await expect(card('src-1')).toContainText('38 total, 38 indexed, 0 waiting, 0 failed');
        await expect(card('src-1')).toContainText('Ada Admin');
        await expect(card('src-1')).toContainText(/3 Nov 2026/);
        await expect(card('src-1').locator('img[src^="data:image/svg"]')).toBeVisible();
        await expect(card('paused')).toContainText('Paused');
        await expect(card('going')).toContainText('Removing');
        await expect(card('orphan')).not.toContainText('Ada Admin');
        for (const id of ['paused', 'bare']) await expect(card(id).getByRole('button', { name: 'Action needed' })).toBeVisible();
        const window = page.viewportSize()!.width;
        for (const id of ['src-1', 'paused', 'bare', 'going', 'orphan']) {
          const box = (await card(id).boundingBox())!;
          expect(box.x + box.width, id).toBeLessThanOrEqual(window);
          for (const button of await card(id).getByRole('button').all()) {
            const edge = (await button.boundingBox())!;
            expect(edge.x + edge.width, `a button of ${id}`).toBeLessThanOrEqual(box.x + box.width);
          }
        }
        await expectEllipsis(card('paused').getByText(LONG, { exact: true }));
        const cardEdge = (await card('paused').boundingBox())!;
        for (const badge of [card('paused').getByText('Paused', { exact: true }), card('paused').getByRole('button', { name: 'Action needed' })]) {
          const box = (await badge.boundingBox())!;
          expect(box.x + box.width, 'a badge is pushed out of the card').toBeLessThanOrEqual(cardEdge.x + cardEdge.width);
        }
        // A short name is read whole at any width; the badges make room for it.
        const name = card('bare').getByText('Wiki pages');
        expect(await name.evaluate((el) => el.scrollWidth - el.clientWidth), 'the name is cut').toBeLessThanOrEqual(0);
        await shot(page, '11-several');

        await page.goto(`${SOURCE_PAGE}&sourceId=paused`);
        await expect(page.getByText(LONG)).toBeVisible();
        for (const control of [page.getByText(LONG), page.getByText('Paused', { exact: true }), page.getByRole('button', { name: 'Resume' }), page.getByRole('button', { name: 'Remove source' })]) {
          const box = (await control.boundingBox())!;
          expect(box.x + box.width).toBeLessThanOrEqual(window);
        }
        const heading = (await page.getByRole('heading').filter({ hasText: LONG }).boundingBox())!;
        const back = (await page.getByRole('button', { name: 'Custom sources' }).boundingBox())!;
        expect(heading.x, 'the name stands beside its icon').toBeGreaterThan(back.x + 20);
        await shot(page, '11c-long-name-page');
      });

      test('the keyboard goes through a card and opens it, and focus shows', async ({ page }) => {
        await stub(page, severalSources());
        await page.goto(SOURCE_PAGE);
        const first = page.getByTestId('custom-source-card-src-1');
        await expect(first).toContainText('38 total');
        const names = ['CRM notes', 'Manage CRM notes', '38 total, 38 indexed, 0 waiting, 0 failed'];
        const seen: string[] = [];
        for (let i = 0; i < 40 && seen.at(-1) !== names[2]; i += 1) {
          await page.keyboard.press('Tab');
          const here = await page.evaluate(() => {
            const copy = document.activeElement!.cloneNode(true) as Element;
            copy.querySelectorAll('[aria-hidden="true"]').forEach((icon) => icon.remove());
            return (copy.getAttribute('aria-label') || copy.textContent || '').trim();
          });
          if (names.includes(here)) {
            expect(await focusShows(page), `focus on ${here}`).toBe(true);
            expect(await outlineCutBy(page), `the focus outline of ${here} is cut`).toEqual([]);
            if (here === names[1]) await shot(page, '11b-focus');
          }
          seen.push(here);
        }
        expect(seen.slice(-3), seen.join(' | ')).toEqual(names);
        await first.getByRole('button', { name: 'Manage CRM notes' }).press('Enter');
        await expect(page).toHaveURL(/sourceId=src-1/);
      });

      test('a rename by keyboard leaves the focus on the name, where it shows', async ({ page }) => {
        const server = await stub(page);
        await page.route('**/api/v1/connectors/src-1/name', (route) => {
          server.sources = [source({ name: (route.request().postDataJSON() as { instanceName: string }).instanceName })];
          return route.fulfill({ json: {} });
        });
        await page.goto(SOURCE_PAGE);
        const named = (name: string) => page.getByTestId('custom-source-card-src-1').getByRole('button', { name, exact: true });
        const field = page.getByRole('textbox', { name: 'Instance name' });

        // Enter saves the new name; Escape, from the saved one, throws away what was typed.
        for (const [key, from, typed] of [['Enter', 'CRM notes', 'Sales notes'], ['Escape', 'Sales notes', 'Thrown away']]) {
          await named(from).press('Enter');
          await expect(field).toBeFocused();
          await field.fill(typed);
          await field.press(key);
          await expect(named('Sales notes')).toBeFocused();
          await expect(named('Sales notes')).toHaveAccessibleDescription('Rename');
          expect(await focusShows(page), `focus after ${key}`).toBe(true);
          expect(await outlineCutBy(page), `the focus outline after ${key} is cut`).toEqual([]);
        }
      });

      test('a figure opens All records, which says why it lists fewer', async ({ page }) => {
        await stub(page, {
          ...severalSources(),
          records: [{
            id: 'rec-1', name: 'contract-501.pdf', nodeType: 'record', parentId: null, origin: 'CONNECTOR', connectorId: 'src-1',
            connector: 'Custom Source',
            hasChildren: false, sharingStatus: 'private', indexingStatus: 'COMPLETED',
            permission: { role: 'READER', canEdit: false, canDelete: false },
          }],
        });
        await page.goto(`${SOURCE_PAGE}&sourceId=src-1`);
        await expect(page.getByText('Content is sent by your program')).toBeVisible();
        await shot(page, '12-source-details');
        const figure = page.getByTestId('custom-source-count-indexed').getByRole('button');
        await figure.focus();
        await page.keyboard.press('Shift+Tab');
        await page.keyboard.press('Tab');
        expect(await focusShows(page), 'focus on a figure').toBe(true);
        await page.keyboard.press('Enter');
        await expect(page).toHaveURL(/knowledge-base/);
        await expect(page.getByText('contract-501.pdf')).toBeVisible();
        await expect(page.getByText("This list is shorter than the connector's count")).toBeVisible();
        await shot(page, '13-all-records-fewer');
      });

      test('an ordinary connector card, to set beside a source card', async ({ page }) => {
        const drive = source({
          _key: 'drv-1', name: 'Team drive', type: 'Drive', appGroup: 'Google Workspace', authType: 'OAUTH',
          isAuthenticated: true, supportsSync: true, createdBy: ADA, updatedBy: ADA, createdAtTimestamp: MADE,
        });
        const server = await stub(page, { sources: [drive] });
        await page.goto('/workspace/connectors/team/?connectorType=Drive');
        await expect(page.getByText('Team drive').first()).toBeVisible();
        await shot(page, '14-ordinary');

        server.sources = [{ ...drive, name: LONG, actionItems: [{ code: 'x', title: 'Sign in again', message: 'Sign in again', severity: 'warning' }] }];
        await page.reload();
        // The card's own name, not the page heading: it is the one that renames.
        const name = page.getByRole('button', { name: LONG }).getByText(LONG, { exact: true });
        await expectEllipsis(name);
        const badge = (await page.getByRole('button', { name: 'Action needed' }).boundingBox())!;
        const manage = (await page.getByRole('button', { name: 'Manage' }).boundingBox())!;
        const text = (await name.boundingBox())!;
        expect(text.x + text.width, 'the name runs under the badge').toBeLessThanOrEqual(badge.x);
        expect(badge.x + badge.width, 'the badge runs under the button').toBeLessThanOrEqual(manage.x);
        expect(manage.x + manage.width).toBeLessThanOrEqual(page.viewportSize()!.width);
        await shot(page, '14b-ordinary-long-name');
      });

      test('nothing of custom sources while the switch is off and none exist', async ({ page }) => {
        const server = await stub(page, { flag: false, sources: [] });
        await page.goto(`${SOURCE_PAGE}&sourceId=src-1`);
        await page.waitForURL((url) => url.pathname === '/workspace/connectors/team/' && !url.search);
        await expect(page.getByRole('heading', { name: 'Connectors' })).toBeVisible();
        await expect(page.getByTestId('connector-card-Custom Source')).toHaveCount(0);
        expect(server.urls.filter((u) => u.includes('ingest-admin'))).toEqual([]);
      });

      test('a switch that cannot be read is said, not shown as a blank page', async ({ page }) => {
        await stub(page, { flagsUnread: true, sources: [] });
        await page.goto(SOURCE_PAGE);
        await expect(page.getByRole('button', { name: 'Try again' })).toBeVisible();
        await shot(page, '10b-switch-unread');
      });

      test('a source that exists can still be paused and removed while the switch is off', async ({ page }) => {
        const server = await stub(page, {
          flag: false,
          credentials: [{ clientId: 'cl_7Qd2', createdAt: '2026-12-23T09:00:00Z', lastUsedAt: null }],
        });
        await page.goto(`${SOURCE_PAGE}&sourceId=src-1`);
        const off = page.getByText('Custom sources are turned off in Labs.');
        await expect(off).toBeVisible();
        await expect(page.getByRole('button', { name: 'Revoke' })).toBeVisible();
        await shot(page, '10-switched-off');
        server.closed = 'restore';
        await page.reload();
        const closed = page.getByText('PipesHub was restored from a backup.');
        await expect(closed).toBeVisible();
        await expect(off).toBeVisible();
        expect((await closed.boundingBox())!.y, 'closed comes before turned off').toBeLessThan((await off.boundingBox())!.y);
        await expect(page.getByRole('button', { name: 'Revoke' })).toBeVisible();
        await expect(page.getByRole('button', { name: 'Renew' })).toHaveCount(0);
        await shot(page, '10c-switched-off-and-closed');
        await page.getByRole('button', { name: 'Pause' }).click();
        await expect(page.getByRole('button', { name: 'Resume' })).toHaveCount(0);
        await expect(page.getByRole('button', { name: 'Create credential' })).toHaveCount(0);
        await page.getByRole('button', { name: 'Remove source' }).click();
        await page.getByRole('alertdialog').getByRole('button', { name: 'Remove source' }).click();
        await page.waitForURL((url) => !url.search);
        // Not an empty page: the connectors themselves.
        await expect(page.getByRole('heading', { name: 'Connectors' })).toBeVisible();
        expect(server.writes).toContain('DELETE /api/v1/connectors/src-1');
      });
    });
  }
}
