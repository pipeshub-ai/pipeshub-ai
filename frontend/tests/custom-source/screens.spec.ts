import { expect, test, type Page } from '@playwright/test';
import { capture, expectWithinWindow, SECRET, stub, VIEWPORTS } from './stub';

const SOURCE_PAGE = '/workspace/connectors/team/?connectorType=Custom+Source';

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
        // The closed note stands above the sections and has nothing to stop at.
        expect(at[2], seen.join(' | ')).toBe(at[1] + 1);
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
