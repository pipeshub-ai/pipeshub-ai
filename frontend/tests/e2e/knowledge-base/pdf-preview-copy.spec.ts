import { test, expect } from '../fixtures/api-context.fixture';
import { MIME, makePdf } from '../helpers/record-stream.helper';
import { createTestKb, deleteTestKb, makeKbName, uploadFileByApi } from './kb-upload.helpers';

/**
 * Text selected in the PDF preview is copied by Ctrl+C. The preview's pdf.js text layer once cancelled every copy
 * without writing the selection (react-pdf-highlighter's `textLayerMode: 2` is ENABLE_PERMISSIONS in pdf.js 4), so
 * the text highlighted but the clipboard kept what it had. The unit form is
 * app/components/file-preview/renderers/__tests__/pdf-renderer.copy.test.tsx.
 *
 * Run with:
 *   npm run test:e2e -- tests/e2e/knowledge-base/pdf-preview-copy.spec.ts
 * Needs a running stack (see tests/e2e/README.md). Chromium only: it reads the clipboard.
 */
const BEFORE = 'clipboard before the copy';

test.describe('PDF preview copy', () => {
  let kbId = '';

  test.beforeAll(async ({ apiContext }) => {
    kbId = (await createTestKb(apiContext, makeKbName('pdf-copy'))).id;
  });

  test.afterAll(async ({ apiContext }) => {
    if (kbId) await deleteTestKb(apiContext, kbId);
  });

  test('copies the text selected in the text layer', async ({ page, context, browserName }) => {
    // Every project here runs Chromium; another browser fails rather than skips, so the check is never lost silently.
    expect(browserName, 'reads the clipboard through Chromium permissions: run it in a Chromium project').toBe('chromium');
    const recordId = await uploadFileByApi(kbId, { name: 'copy.pdf', mimeType: MIME.pdf, buffer: makePdf(1) });
    await context.grantPermissions(['clipboard-read', 'clipboard-write']);

    await page.goto(`/record/${recordId}/preview`);
    const text = page.locator('.textLayer span[role="presentation"]', { hasText: 'PAGE-1' });
    await expect(text).toBeVisible({ timeout: 60_000 });
    await page.evaluate((value) => navigator.clipboard.writeText(value), BEFORE);

    const box = await text.boundingBox();
    if (!box) throw new Error('the text layer span has no box');
    await page.mouse.move(box.x + 1, box.y + box.height / 2);
    await page.mouse.down();
    await page.mouse.move(box.x + box.width - 1, box.y + box.height / 2, { steps: 10 });
    await page.mouse.up();
    expect(await page.evaluate(() => window.getSelection()?.toString() ?? '')).toContain('PAGE-1');

    await page.keyboard.press('Control+C');
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toContain('PAGE-1');
  });
});
