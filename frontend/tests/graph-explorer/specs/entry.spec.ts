import { expect, test } from '@playwright/test';
import { drawnNodeIds, fake, openExplorer, urlParams, waitForNodes, UI } from './helpers';

test.describe('entry', () => {
  test('a record link opens the graph and the address becomes the node id, nothing else', async ({ page }) => {
    const { errors } = await openExplorer(page, '/?record=rec-0');
    await waitForNodes(page, 2);
    await expect.poll(() => urlParams(page).get('node')).toMatch(/^block:b\d{4}$/);
    expect(urlParams(page).has('record')).toBe(false);
    expect([...urlParams(page).keys()].every((k) => ['node', 'at', 'dir', 'types', 'tests'].includes(k))).toBe(true);
    expect(errors).toEqual([]);
  });

  test('repo, file and symbol resolve to that function', async ({ page }) => {
    await openExplorer(page, '/?repo=acme/shop&file=src/mod_5/file_5.py&symbol=function:fn_126');
    await waitForNodes(page, 1);
    await expect.poll(() => urlParams(page).get('node')).toBe('block:b0126');
    await expect(page.getByRole('heading', { name: 'fn_126' })).toBeVisible();
  });

  test('a node link opens that node', async ({ page }) => {
    await openExplorer(page, '/?node=block:b0001');
    await waitForNodes(page, 2);
    expect((await drawnNodeIds(page)).includes('block:b0001')).toBe(true);
  });

  test('a target in a test file is "not available" while tests are off, with the hint, and opens with tests=1', async ({ page }) => {
    await openExplorer(page, '/?record=rec-4');
    await expect(page.getByText("This item isn't available.")).toBeVisible();
    await expect(page.getByText('Test files are hidden. If the item is in test code, turn on Include tests.')).toBeVisible();
    await openExplorer(page, '/?record=rec-4&tests=1');
    await waitForNodes(page, 1);
  });

  test('a record that does not exist says the same words as one the viewer cannot read', async ({ page }) => {
    await openExplorer(page, '/?record=rec-999');
    const missing = await page.getByText("This item isn't available.").innerText();
    await openExplorer(page, '/?record=rec-4');
    expect(await page.getByText("This item isn't available.").innerText()).toBe(missing);
  });

  test('an ambiguous repository name says so and names the repositories that match', async ({ page }) => {
    await openExplorer(page, '/?repo=shop&file=src/mod_5/file_5.py');
    const notice = page.getByText(/More than one repository has that name\./);
    await expect(notice).toBeVisible();
    await expect(notice).toContainText('Matching repositories: GitHub:acme/shop, GitLab:acme/shop.');
    await expect(page.locator('body')).not.toContainText('Call again');
  });

  test('hostile and malformed parameters change nothing and break nothing', async ({ page }) => {
    const { errors } = await openExplorer(page, '/?node=../../etc&dir=sideways&types=<script>alert(1)</script>&tests=yes&record=../x&repo=' + 'a'.repeat(400));
    await expect(page.getByText(UI.findCode, { exact: true })).toBeVisible();
    expect(await drawnNodeIds(page)).toEqual([]);
    expect(errors).toEqual([]);
  });

  test('search first: choose a repository, type, press Enter, and the graph is drawn', async ({ page }) => {
    await openExplorer(page, '/');
    await expect(page.getByLabel('Search code')).toBeDisabled();
    await page.getByRole('combobox', { name: 'Repository' }).click();
    await page.getByRole('option', { name: 'acme/shop' }).click();
    const box = page.getByRole('combobox', { name: 'Search code' });
    await box.fill('fn_12');
    await expect(page.getByRole('listbox', { name: 'Search results' }).getByRole('option').first()).toBeVisible();
    await box.press('Enter');
    await waitForNodes(page, 2);
    await expect.poll(() => urlParams(page).get('node')).toMatch(/^block:/);
  });

  test('"/" goes to the search box, or to the repository choice before one is chosen', async ({ page }) => {
    await openExplorer(page, '/');
    await page.locator('body').click({ position: { x: 5, y: 5 } });
    await page.keyboard.press('/');
    await expect(page.getByRole('combobox', { name: 'Repository' })).toBeFocused();
    await page.keyboard.press('Escape');
    await page.getByRole('combobox', { name: 'Repository' }).click();
    await page.getByRole('option', { name: 'acme/shop' }).click();
    await page.locator('body').click({ position: { x: 5, y: 5 } });
    await page.keyboard.press('/');
    await expect(page.getByRole('combobox', { name: 'Search code' })).toBeFocused();
  });

  test('"/" typed into a field is a character, and does nothing while a dialog or a list is open', async ({ page }) => {
    await openExplorer(page, '/?repo=acme/shop');
    const box = page.getByRole('combobox', { name: 'Search code' });
    await box.fill('src');
    await box.press('/');
    await expect(box).toHaveValue('src/');

    // Editable text that is not an input.
    await page.evaluate(() => {
      const note = document.createElement('div');
      note.id = 'note';
      note.contentEditable = 'true';
      document.body.append(note);
      note.focus();
    });
    await page.keyboard.press('/');
    await expect(page.locator('#note')).toHaveText('/');
    await expect(box).not.toBeFocused();
    await page.evaluate(() => document.getElementById('note')?.remove());

    // A dialog of the app over the page, with the focus in it and with the focus on the page.
    for (const role of ['dialog', 'alertdialog']) {
      for (const inside of [true, false]) {
        await page.evaluate(([kind, focusIn]) => {
          (document.activeElement as HTMLElement | null)?.blur();
          const dialog = document.createElement('div');
          dialog.id = 'dialog';
          dialog.setAttribute('role', kind as string);
          dialog.innerHTML = '<button>Close</button>';
          document.body.append(dialog);
          if (focusIn) dialog.querySelector('button')?.focus();
        }, [role, inside] as const);
        await page.keyboard.press('/');
        await expect(box, `${role}, focus ${inside ? 'in it' : 'on the page'}`).not.toBeFocused();
        await page.evaluate(() => document.getElementById('dialog')?.remove());
      }
    }

    // With the dialog gone the key works again.
    await page.keyboard.press('/');
    await expect(box).toBeFocused();

    await page.getByRole('combobox', { name: 'Repository' }).click();
    await page.keyboard.press('/');
    await expect(page.getByRole('option', { name: 'acme/shop' })).toBeVisible();
    // The open list hides the rest of the page from a look-up by role.
    await expect(page.locator('input[role=combobox]')).not.toBeFocused();
  });

  test('opening a result found with "/" leaves the focus out of the search, so the picture\'s keys work', async ({ page }) => {
    await openExplorer(page, '/?repo=acme/shop');
    const box = page.getByRole('combobox', { name: 'Search code' });
    await expect(box).toBeEnabled();
    await page.keyboard.press('/');
    await expect(box).toBeFocused();
    await box.fill('fn_12');
    await expect(page.getByRole('listbox', { name: 'Search results' }).getByRole('option').first()).toBeVisible();
    await box.press('Enter');
    await waitForNodes(page, 2);
    await expect(box).toBeVisible();
    await expect(box).not.toBeFocused();
    await page.keyboard.press('/');
    await expect(box).toBeFocused();
  });

  test('?repo= alone scopes the search, and an unknown repo is ignored', async ({ page }) => {
    await openExplorer(page, '/?repo=acme/shop');
    await expect(page.getByLabel('Search code')).toBeEnabled();
    await openExplorer(page, '/?repo=acme/nothing');
    await expect(page.getByLabel('Search code')).toBeDisabled();
    await expect(page.getByLabel('Search code')).toHaveAttribute('placeholder', 'Choose a repository first');
  });

  test('a one-character search says to type more, and search results do not push the graph down', async ({ page }) => {
    await openExplorer(page, '/?repo=acme/shop&record=rec-0');
    await waitForNodes(page, 2);
    const before = await page.getByRole('toolbar').boundingBox();
    const box = page.getByRole('combobox', { name: 'Search code' });
    await box.fill('f');
    await expect(page.getByText('Type at least 2 characters.')).toBeVisible();
    expect((await page.getByRole('toolbar').boundingBox())?.y).toBe(before?.y);
    await box.fill('fn_1');
    await expect(page.getByRole('listbox', { name: 'Search results' })).toBeVisible();
    expect((await page.getByRole('toolbar').boundingBox())?.y).toBe(before?.y);
  });

  test('a search the server cut short says so where it can be seen, under the results, not behind them', async ({ page }) => {
    await openExplorer(page, '/?repo=acme/shop&record=rec-0');
    await waitForNodes(page, 2);
    await fake(page, (f) => { f.searchReadCap = 1; });
    await page.getByRole('combobox', { name: 'Search code' }).fill('fn_1');
    await expect(page.getByRole('listbox', { name: 'Search results' }).getByRole('option')).toHaveCount(1);
    const hint = page.getByText('Showing the first matches. Type more to narrow the search.');
    await expect(hint).toBeVisible();
    // Visible to the eye too: the hint, not the list, is what is drawn at its own centre.
    const onTop = await hint.evaluate((el) => {
      const r = el.getBoundingClientRect();
      return el.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2));
    });
    expect(onTop).toBe(true);
  });
});
