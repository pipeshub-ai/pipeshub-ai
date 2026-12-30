import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from 'fs';
import { tmpdir } from 'os';
import { join } from 'path';
import { test, expect } from '../fixtures/api-context.fixture';
import {
  DEFAULT_MAX_FILE_SIZE_BYTES,
  makeKbName,
  createTestKb,
  deleteTestKb,
  fetchMaxFileSizeBytes,
  makeFiles,
  openUploadSidebar,
  validPdfBuffer,
  writeOversizeFiles,
  writeExactSizeFile,
} from './kb-upload.helpers';

/**
 * End-to-end coverage of the Collections file-upload flow against a real backend.
 *
 * Each describe block owns its KB lifecycle: a real KB is created before the
 * tests run and deleted after. File uploads hit the actual Node.js API, which
 * streams SSE per-file outcomes back to the browser. No network interception is
 * used — every outcome (success, oversize rejection, unsupported type, duplicate)
 * is driven by the real server-side validation.
 *
 * Run with:
 *   npm run test:e2e -- tests/e2e/knowledge-base/kb-upload.spec.ts
 *
 * Prerequisites:
 *   - Backend running at NEXT_PUBLIC_API_BASE_URL (default http://localhost:3000)
 *   - Frontend running at BASE_URL (default http://localhost:3001)
 *   - Auth state in .auth/user.json (run the setup project first)
 *
 * Coverage:
 *   selection             — Save disabled until a file is chosen
 *   1 file                — single accepted file → completed row
 *   multi-batch           — 12 files across batches → all complete, header count
 *   folder                — webkitdirectory upload preserves hierarchy → all complete
 *   mixed                 — accepted + oversize + unsupported settle independently
 *   all unsupported       — every file fails with UNSUPPORTED_TYPE
 *   duplicates            — DUPLICATE_NAME reported as failed
 *   reason text           — failed row shows the server's rejection message
 *   tab filter            — Failed tab filters the tracker to failed rows
 *   cancel                — Cancel closes sidebar and fires no upload request
 *   scale                 — 50 files in one go without breaking the tracker
 *   multi-dot filename    — last-dot extension rule (report.v2.pdf → ext=pdf)
 *   within-batch dup      — second copy of same name in one batch fails
 *   at-size-limit         — exactly maxBytes passes the size check
 *   special chars         — spaces, hyphens, parens in filename
 *   mixed folder types    — pdf completes, xyz fails in same folder upload
 *   All tab default       — activeTab initialises to 'all'
 *   Failed tab count      — tab badge shows correct failed count
 *   both inputs           — file and folder inputs both attached when sidebar open
 *   extension-in-name     — pdf.pdf, report.pdf.pdf, document.txt.pdf all complete
 *   3-file 2-same-name    — [a, b, a] → 2 complete, 1 fails as duplicate
 *   baseline              — route renders without crashing
 *
 * Size-aware batching (frontend splits by cumulative file size, not fixed count):
 *   size-batch count cap  — 52 tiny files split into 50+2 by maxFilesPerBatch
 *   size-batch folder     — folder with varied file sizes preserves hierarchy
 *   size-batch nested     — deeply nested folder structure intact after size-batching
 *
 * Client-side size validation (oversized files rejected before any backend request):
 *   client-gate single    — 1 oversized file fails instantly, 0 upload requests
 *   client-gate all       — 2 oversized files fail instantly, 0 upload requests
 *   client-gate mixed     — oversized files fail at frontend, valid files upload normally
 *   client-gate message   — failed row shows the size limit error message
 *
 * Selection hierarchy UI (pre-Save folder tree + compact add):
 *   hierarchy visible     — nested folder/file rows render before Save
 *   remove nested file    — X on a file prunes that path from the tree
 *   remove subfolder      — X on a folder removes all files under it
 *   compact file +        — dashed zone swaps for compact + after files selected
 *   compact adds more     — compact input appends more files to selection
 *   remove selected file  — X on a file row updates the file list
 *   compact folder +      — dashed folder zone swaps for compact + after folder selected
 */

const completedRows = (page: import('@playwright/test').Page) =>
  page.locator('[data-testid="upload-item-row"][data-status="completed"]');
const failedRows = (page: import('@playwright/test').Page) =>
  page.locator('[data-testid="upload-item-row"][data-status="failed"]');

/** A request that sends files. Opening the sidebar also asks, with a GET, whether an upload would be accepted. */
const sendsFiles = (req: import('@playwright/test').Request) =>
  req.method() !== 'GET' && /knowledgebase.*upload/i.test(req.url());

// ---------------------------------------------------------------------------
// Main suite — shared KB for all non-duplicate tests
// ---------------------------------------------------------------------------

test.describe('Knowledge Base Upload', () => {
  // serial: all tests share one worker → beforeAll runs once → one KB created.
  // Without this, fullyParallel distributes tests across workers and each
  // worker runs beforeAll independently, creating dozens of KBs.
  test.describe.configure({ mode: 'serial' });

  let kbId: string;
  let realMaxBytes: number;

  test.beforeAll(async ({ apiContext }) => {
    const kb = await createTestKb(apiContext, makeKbName('main'));
    kbId = kb.id;
    realMaxBytes = await fetchMaxFileSizeBytes(apiContext);
  });

  test.afterAll(async ({ apiContext }) => {
    await deleteTestKb(apiContext, kbId);
  });

  test('Save is disabled until at least one file is selected', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    const save = page.getByTestId('upload-sidebar-save');
    await expect(save).toBeDisabled();
  });

  test('one file within limits renders a completed row @smoke', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    await input!.setInputFiles(makeFiles(1, { prefix: 'ok-single' }));
    await page.getByTestId('upload-sidebar-save').click();

    await expect(page.getByTestId('upload-progress-tracker')).toBeVisible({ timeout: 15_000 });
    await expect(completedRows(page)).toHaveCount(1, { timeout: 30_000 });
    await expect(failedRows(page)).toHaveCount(0);
  });

  test('12 files across multiple batches all complete', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    // 12 files exercises multi-batch fan-out (size-aware batching groups by
    // cumulative file size, but tiny files still fit in one batch by size).
    await input!.setInputFiles(makeFiles(12, { prefix: 'ok-multi' }));
    await page.getByTestId('upload-sidebar-save').click();

    const tracker = page.getByTestId('upload-progress-tracker');
    await expect(tracker).toBeVisible({ timeout: 15_000 });
    await expect(failedRows(page)).toHaveCount(0, { timeout: 60_000 });
    await expect(tracker).toContainText('12/12', { timeout: 60_000 });
  });

  test('uploads a folder, preserving hierarchy, and completes each file', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    // webkitdirectory upload needs real files on disk so the browser can derive
    // webkitRelativePath (the folder hierarchy the backend reconstructs).
    const dir = mkdtempSync(join(tmpdir(), 'e2e-upload-'));
    mkdirSync(join(dir, 'sub'));
    writeFileSync(join(dir, 'ok-folder-root.pdf'), validPdfBuffer(256, 'root'));
    writeFileSync(join(dir, 'sub', 'ok-folder-nested.pdf'), validPdfBuffer(256, 'nested'));
    try {
      await page.getByTestId('upload-input-folder').setInputFiles(dir);
      await page.getByTestId('upload-sidebar-save').click();

      await expect(page.getByTestId('upload-progress-tracker')).toBeVisible({ timeout: 15_000 });
      await expect(completedRows(page)).toHaveCount(2, { timeout: 30_000 });
      await expect(failedRows(page)).toHaveCount(0);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  test('mixed batch: accepted, oversize, and unsupported files settle independently', async ({
    page,
  }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    // All files go to disk so we can pass a uniform string[] to setInputFiles
    // (Playwright does not allow mixing buffer objects with path strings).
    const dir = mkdtempSync(join(tmpdir(), 'e2e-mixed-batch-'));
    writeFileSync(join(dir, 'ok-mixed-00.pdf'), validPdfBuffer(256, 'ok-mixed-0'));
    writeFileSync(join(dir, 'ok-mixed-01.pdf'), validPdfBuffer(256, 'ok-mixed-1'));
    writeFileSync(join(dir, 'oversize.pdf'), validPdfBuffer(realMaxBytes + 1, 'oversize'));
    writeFileSync(join(dir, 'bad-mixed-00.xyz'), 'unsupported content');
    try {
      await input!.setInputFiles([
        join(dir, 'ok-mixed-00.pdf'),
        join(dir, 'ok-mixed-01.pdf'),
        join(dir, 'oversize.pdf'),
        join(dir, 'bad-mixed-00.xyz'),
      ]);
      await page.getByTestId('upload-sidebar-save').click();

      await expect(page.getByTestId('upload-progress-tracker')).toBeVisible({ timeout: 15_000 });
      // 2 valid files complete; 1 oversize + 1 unsupported type fail.
      await expect(completedRows(page)).toHaveCount(2, { timeout: 60_000 });
      await expect(failedRows(page)).toHaveCount(2, { timeout: 60_000 });
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  test('all unsupported types: every file is rejected', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    // .exe is in extensionToMimeType → backend accepts it.
    // .xyz is not in the map → rejected as UNSUPPORTED_TYPE.
    await input!.setInputFiles(
      makeFiles(3, { prefix: 'bad-all', ext: 'xyz', mimeType: 'application/octet-stream' }),
    );
    await page.getByTestId('upload-sidebar-save').click();

    await expect(page.getByTestId('upload-progress-tracker')).toBeVisible({ timeout: 15_000 });
    await expect(failedRows(page)).toHaveCount(3, { timeout: 30_000 });
    await expect(completedRows(page)).toHaveCount(0);
  });

  test('failed row shows the rejection message for an oversized file', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    const { paths, cleanup } = writeOversizeFiles(realMaxBytes, 1);
    try {
      await input!.setInputFiles(paths);
      await page.getByTestId('upload-sidebar-save').click();

      const row = failedRows(page).first();
      await expect(row).toBeVisible({ timeout: 15_000 });
      await expect(row).toContainText(/larger than the \d+ MB limit/i, { timeout: 30_000 });
    } finally {
      cleanup();
    }
  });

  test('the Failed tab filters the tracker to failed rows', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    await input!.setInputFiles([
      ...makeFiles(2, { prefix: 'ok-tab' }),
      ...makeFiles(2, { prefix: 'bad-tab', ext: 'xyz', mimeType: 'application/octet-stream' }),
    ]);
    await page.getByTestId('upload-sidebar-save').click();

    await expect(page.getByTestId('upload-progress-tracker')).toBeVisible({ timeout: 15_000 });
    await expect(completedRows(page)).toHaveCount(2, { timeout: 30_000 });

    await page.getByRole('tab', { name: /failed/i }).click();
    await expect(failedRows(page)).toHaveCount(2);
    await expect(completedRows(page)).toHaveCount(0);
  });

  test('Cancel closes the sidebar and fires no upload', async ({ page }) => {
    // Count requests that actually reach the upload endpoint before cancelling.
    let uploadCalls = 0;
    page.on('request', (req) => {
      if (sendsFiles(req)) uploadCalls += 1;
    });

    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    await input!.setInputFiles(makeFiles(1, { prefix: 'ok-dismiss' }));
    await expect(page.getByTestId('upload-selected-file-row')).toHaveCount(1);

    // Use testid — getByRole({ name: 'Cancel' }) also matches remove buttons when
    // the filename contains "cancel" (e.g. ok-cancel-0.pdf → aria-label
    // "Remove ok-cancel-0.pdf"), which is a Playwright strict-mode violation.
    await page.getByTestId('upload-sidebar-cancel').click();
    await expect(page.getByTestId('upload-sidebar-cancel')).toHaveCount(0, {
      timeout: 5_000,
    });

    expect(uploadCalls).toBe(0);
    await expect(page.getByTestId('upload-progress-tracker')).toHaveCount(0);
  });

  test('uploads 50 files in one go without breaking the tracker', async ({ page }) => {
    test.setTimeout(150_000); // ~5s sidebar + 90s 50-file upload + 55s headroom
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    // 50 tiny files → size-batched (all fit well under 95MB budget). Verifies
    // the tracker handles a larger set without row-cap truncation or counter desync.
    await input!.setInputFiles(makeFiles(50, { prefix: 'ok-scale' }));
    await page.getByTestId('upload-sidebar-save').click();

    const tracker = page.getByTestId('upload-progress-tracker');
    await expect(tracker).toBeVisible({ timeout: 15_000 });
    await expect(tracker).toContainText('50/50', { timeout: 90_000 });
    await expect(failedRows(page)).toHaveCount(0);
  });

  test('file with a multi-dot name completes (last-dot extension rule)', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    // "v2" is NOT the extension — "pdf" (after the last dot) is.
    // Regression guard: an earlier bug extracted "v2" as the extension and
    // rejected the file as an unsupported type.
    await input!.setInputFiles([
      { name: 'report.v2.pdf', mimeType: 'application/pdf', buffer: validPdfBuffer(256, 'multi-dot') },
    ]);
    await page.getByTestId('upload-sidebar-save').click();

    await expect(page.getByTestId('upload-progress-tracker')).toBeVisible({ timeout: 15_000 });
    await expect(completedRows(page)).toHaveCount(1, { timeout: 30_000 });
    await expect(failedRows(page)).toHaveCount(0);
  });

  test('within-batch duplicate: second copy of same filename fails', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    // Two entries with identical names in one setInputFiles call exercises the
    // Python service's within-batch duplicate detection. The first copy must
    // complete; the second must fail with a DUPLICATE_NAME message.
    await input!.setInputFiles([
      { name: 'within-batch-dup.pdf', mimeType: 'application/pdf', buffer: validPdfBuffer(256, 'copy-A') },
      { name: 'within-batch-dup.pdf', mimeType: 'application/pdf', buffer: validPdfBuffer(256, 'copy-B') },
    ]);
    await page.getByTestId('upload-sidebar-save').click();

    await expect(page.getByTestId('upload-progress-tracker')).toBeVisible({ timeout: 15_000 });
    await expect(completedRows(page)).toHaveCount(1, { timeout: 30_000 });
    await expect(failedRows(page)).toHaveCount(1, { timeout: 30_000 });
    await expect(failedRows(page).first()).toContainText(/already exists/i);
  });

  test('file at exactly the size limit is not rejected as oversized', async ({ page }) => {
    test.setTimeout(120_000);
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    // Boundary: the size check is strictly greater-than, so exactly realMaxBytes
    // must pass the file processor. Whether indexing succeeds is separate.
    // Written to disk to avoid Playwright's 50 MB in-memory buffer cap.
    const { path: filePath, cleanup } = writeExactSizeFile(realMaxBytes);
    try {
      await input!.setInputFiles(filePath);
      await page.getByTestId('upload-sidebar-save').click();

      const tracker = page.getByTestId('upload-progress-tracker');
      await expect(tracker).toBeVisible({ timeout: 15_000 });

      // Wait for the row to leave "uploading" state (completes or fails at indexing).
      await expect(
        page.locator('[data-testid="upload-item-row"][data-status="uploading"]'),
      ).toHaveCount(0, { timeout: 90_000 });

      // Size-limit rejections emit a specific phrase; it must not appear here.
      await expect(tracker).not.toContainText(/larger than the \d+ MB limit/i);
    } finally {
      cleanup();
    }
  });

  test('filename with spaces and special characters completes', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    await input!.setInputFiles([
      { name: 'my report (draft) v2.pdf', mimeType: 'application/pdf', buffer: validPdfBuffer(256, 'spaces') },
      { name: 'file-with-hyphens_and_underscores.pdf', mimeType: 'application/pdf', buffer: validPdfBuffer(256, 'hyphens') },
    ]);
    await page.getByTestId('upload-sidebar-save').click();

    await expect(page.getByTestId('upload-progress-tracker')).toBeVisible({ timeout: 15_000 });
    await expect(completedRows(page)).toHaveCount(2, { timeout: 30_000 });
    await expect(failedRows(page)).toHaveCount(0);
  });

  test('folder upload with mixed types: pdf files complete, xyz files fail', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    const dir = mkdtempSync(join(tmpdir(), 'e2e-mixed-'));
    writeFileSync(join(dir, 'mixed-ok-0.pdf'), validPdfBuffer(256, 'mixed-0'));
    writeFileSync(join(dir, 'mixed-ok-1.pdf'), validPdfBuffer(256, 'mixed-1'));
    writeFileSync(join(dir, 'mixed-bad-0.xyz'), 'unsupported');
    writeFileSync(join(dir, 'mixed-bad-1.xyz'), 'unsupported 2');
    try {
      await page.getByTestId('upload-input-folder').setInputFiles(dir);
      await page.getByTestId('upload-sidebar-save').click();

      await expect(page.getByTestId('upload-progress-tracker')).toBeVisible({ timeout: 15_000 });
      await expect(completedRows(page)).toHaveCount(2, { timeout: 30_000 });
      await expect(failedRows(page)).toHaveCount(2, { timeout: 30_000 });
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  test('All tab is selected by default when tracker opens', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    await input!.setInputFiles(makeFiles(1, { prefix: 'tab-default' }));
    await page.getByTestId('upload-sidebar-save').click();

    const tracker = page.getByTestId('upload-progress-tracker');
    await expect(tracker).toBeVisible({ timeout: 15_000 });

    // activeTab initialises to 'all'; aria-selected="true" confirms it.
    const allTab = tracker.getByRole('tab', { name: /all/i });
    await expect(allTab).toBeVisible();
    await expect(allTab).toHaveAttribute('aria-selected', 'true');
  });

  test('Failed tab badge shows the correct failed count', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    await input!.setInputFiles(
      makeFiles(3, { prefix: 'tab-badge-bad', ext: 'xyz', mimeType: 'application/octet-stream' }),
    );
    await page.getByTestId('upload-sidebar-save').click();

    const tracker = page.getByTestId('upload-progress-tracker');
    await expect(tracker).toBeVisible({ timeout: 15_000 });
    await expect(failedRows(page)).toHaveCount(3, { timeout: 30_000 });

    // Tab label format: "{label} ({count})" — e.g. "Failed (3)".
    const failedTab = tracker.getByRole('tab', { name: /failed/i });
    await expect(failedTab).toContainText('(3)');
  });

  test('upload sidebar renders both File and Folder inputs', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    // Both inputs must be attached when the sidebar is open.
    // If either disappears the entire upload flow breaks silently.
    await expect(page.getByTestId('upload-input-file')).toBeAttached();
    await expect(page.getByTestId('upload-input-folder')).toBeAttached();
  });

  test('files whose name contains a known extension all complete', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    // Regression for the hasExtension storage-guard bug that incorrectly
    // rejected files whose document name ends with a known extension string.
    // The real extension is always the segment after the last dot (last-dot rule).
    await input!.setInputFiles([
      { name: 'pdf.pdf',          mimeType: 'application/pdf', buffer: validPdfBuffer(256, 'a') },
      { name: 'report.pdf.pdf',   mimeType: 'application/pdf', buffer: validPdfBuffer(256, 'b') },
      { name: 'document.txt.pdf', mimeType: 'application/pdf', buffer: validPdfBuffer(256, 'c') },
      { name: 'v2-test.docx.pdf', mimeType: 'application/pdf', buffer: validPdfBuffer(256, 'd') },
      { name: 'v2-test.pdf.docx.pdf', mimeType: 'application/pdf', buffer: validPdfBuffer(256, 'e') },

    ]);
    await page.getByTestId('upload-sidebar-save').click();

    await expect(page.getByTestId('upload-progress-tracker')).toBeVisible({ timeout: 15_000 });
    await expect(completedRows(page)).toHaveCount(5, { timeout: 30_000 });
    await expect(failedRows(page)).toHaveCount(0);
  });

  test('page still loads when there is no upload affordance', async ({ page }) => {
    // Baseline: the route renders without crashing even before any KB is selected.
    await page.goto('/knowledge-base/');
    await expect(page).toHaveURL(/\/knowledge-base\//);
    // Sanity: the default limit constant is a positive number.
    expect(DEFAULT_MAX_FILE_SIZE_BYTES).toBeGreaterThan(0);
  });
});

// ---------------------------------------------------------------------------
// Duplicate detection — isolated KB so the first upload is fresh
// ---------------------------------------------------------------------------

test.describe('Knowledge Base Upload — Duplicate Detection', () => {
  test.describe.configure({ mode: 'serial' });

  let kbId: string;

  test.beforeAll(async ({ apiContext }) => {
    const kb = await createTestKb(apiContext, makeKbName('dup'));
    kbId = kb.id;
  });

  test.afterAll(async ({ apiContext }) => {
    await deleteTestKb(apiContext, kbId);
  });

  test('duplicate names are reported as failed', async ({ page }) => {
    // First upload: file is accepted.
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    await input!.setInputFiles(makeFiles(1, { prefix: 'dup' }));
    await page.getByTestId('upload-sidebar-save').click();

    await expect(page.getByTestId('upload-progress-tracker')).toBeVisible({ timeout: 15_000 });
    await expect(completedRows(page)).toHaveCount(1, { timeout: 30_000 });

    // Second upload: same file name → backend emits DUPLICATE_NAME.
    const input2 = await openUploadSidebar(page, kbId);
    expect(input2, 'Upload Data entry point should be available for the second upload').not.toBeNull();

    await input2!.setInputFiles(makeFiles(1, { prefix: 'dup' }));
    await page.getByTestId('upload-sidebar-save').click();

    await expect(page.getByTestId('upload-progress-tracker')).toBeVisible({ timeout: 15_000 });
    const dupRow = failedRows(page).first();
    await expect(dupRow).toBeVisible({ timeout: 30_000 });
    // The backend emits the human-readable message (not the raw reason code) in
    // the SSE file:failed event; the frontend displays it verbatim in the row.
    // "already exists" matches both the backend message and the i18n fallback.
    await expect(dupRow).toContainText(/already exists/i);
  });

  test('three files where two share a name: two complete, one fails as duplicate', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    // Batch of 3: first and third share a name. The Python service processes
    // them in order; the third is detected as a within-batch duplicate.
    await input!.setInputFiles([
      { name: 'triple-0.pdf', mimeType: 'application/pdf', buffer: validPdfBuffer(256, 'first') },
      { name: 'triple-1.pdf', mimeType: 'application/pdf', buffer: validPdfBuffer(256, 'second') },
      { name: 'triple-0.pdf', mimeType: 'application/pdf', buffer: validPdfBuffer(256, 'third') },
    ]);
    await page.getByTestId('upload-sidebar-save').click();

    await expect(page.getByTestId('upload-progress-tracker')).toBeVisible({ timeout: 15_000 });
    await expect(completedRows(page)).toHaveCount(2, { timeout: 30_000 });
    await expect(failedRows(page)).toHaveCount(1, { timeout: 30_000 });
    await expect(failedRows(page).first()).toContainText(/already exists/i);
  });
});

// ---------------------------------------------------------------------------
// Size-aware batching — validates the size-based batch algorithm works e2e
// ---------------------------------------------------------------------------

test.describe('Knowledge Base Upload — Size-Aware Batching', () => {
  test.describe.configure({ mode: 'serial' });

  let kbId: string;

  test.beforeAll(async ({ apiContext }) => {
    const kb = await createTestKb(apiContext, makeKbName('size-batch'));
    kbId = kb.id;
  });

  test.afterAll(async ({ apiContext }) => {
    await deleteTestKb(apiContext, kbId);
  });

  test('52 tiny files split across two batches by count cap', async ({ page }) => {
    test.setTimeout(180_000);
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    // 52 tiny files exceed maxFilesPerBatch (50), so the batcher must split
    // into two batches: 50 + 2. This exercises the file-count cap without
    // overwhelming the backend with two large concurrent uploads.
    await input!.setInputFiles(makeFiles(52, { prefix: 'sb-tiny' }));
    await page.getByTestId('upload-sidebar-save').click();

    const tracker = page.getByTestId('upload-progress-tracker');
    await expect(tracker).toBeVisible({ timeout: 15_000 });
    await expect(tracker).toContainText('52/52', { timeout: 120_000 });
    await expect(failedRows(page)).toHaveCount(0);
  });

  test('folder with varied file sizes preserves hierarchy after size-sorting', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    // Create a folder with files of different sizes. Size-aware batching sorts
    // files within the folder group by size ascending, which changes which files
    // land in the priming batch. Hierarchy must still be reconstructed correctly
    // by the backend (filePath metadata is preserved regardless of sort order).
    const dir = mkdtempSync(join(tmpdir(), 'e2e-sizebatch-'));
    mkdirSync(join(dir, 'docs'));
    // Large file (10KB) — would sort last
    writeFileSync(join(dir, 'sb-large-root.pdf'), validPdfBuffer(10_000, 'large'));
    // Smallest file — would sort first
    writeFileSync(join(dir, 'sb-small-root.pdf'), validPdfBuffer(256, 'tiny'));
    // Nested files with varied sizes
    writeFileSync(join(dir, 'docs', 'sb-big-nested.pdf'), validPdfBuffer(5_000, 'big'));
    writeFileSync(join(dir, 'docs', 'sb-tiny-nested.pdf'), validPdfBuffer(500, 'small'));
    try {
      await page.getByTestId('upload-input-folder').setInputFiles(dir);
      await page.getByTestId('upload-sidebar-save').click();

      await expect(page.getByTestId('upload-progress-tracker')).toBeVisible({ timeout: 15_000 });
      await expect(completedRows(page)).toHaveCount(4, { timeout: 60_000 });
      await expect(failedRows(page)).toHaveCount(0);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  test('deeply nested folder structure intact after size-based batching', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    // 3 levels deep: root/level1/level2. Files at each level have different
    // sizes so the size-sort reorders them. The backend must still create the
    // full folder tree correctly from the filePath metadata.
    const dir = mkdtempSync(join(tmpdir(), 'e2e-deepnest-'));
    const level1 = join(dir, 'l1');
    const level2 = join(level1, 'l2');
    mkdirSync(level1);
    mkdirSync(level2);
    writeFileSync(join(dir, 'sb-root.pdf'), validPdfBuffer(8_000, 'root'));
    writeFileSync(join(level1, 'sb-mid.pdf'), validPdfBuffer(2_000, 'mid'));
    writeFileSync(join(level2, 'sb-deep.pdf'), validPdfBuffer(500, 'deep'));
    try {
      await page.getByTestId('upload-input-folder').setInputFiles(dir);
      await page.getByTestId('upload-sidebar-save').click();

      await expect(page.getByTestId('upload-progress-tracker')).toBeVisible({ timeout: 15_000 });
      await expect(completedRows(page)).toHaveCount(3, { timeout: 60_000 });
      await expect(failedRows(page)).toHaveCount(0);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });
});

// ---------------------------------------------------------------------------
// Client-side size validation — oversized files rejected before hitting backend
// ---------------------------------------------------------------------------

test.describe('Knowledge Base Upload — Client-Side Size Validation', () => {
  test.describe.configure({ mode: 'serial' });

  let kbId: string;
  let realMaxBytes: number;

  test.beforeAll(async ({ apiContext }) => {
    const kb = await createTestKb(apiContext, makeKbName('client-size'));
    kbId = kb.id;
    realMaxBytes = await fetchMaxFileSizeBytes(apiContext);
  });

  test.afterAll(async ({ apiContext }) => {
    await deleteTestKb(apiContext, kbId);
  });

  test('single oversized file is rejected at the frontend without any backend request', async ({
    page,
  }) => {
    let uploadCalls = 0;
    page.on('request', (req) => {
      if (sendsFiles(req)) uploadCalls += 1;
    });

    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    const { paths, cleanup } = writeOversizeFiles(realMaxBytes, 1);
    try {
      await input!.setInputFiles(paths);
      await page.getByTestId('upload-sidebar-save').click();

      const tracker = page.getByTestId('upload-progress-tracker');
      await expect(tracker).toBeVisible({ timeout: 15_000 });

      // Client-side rejection is synchronous — the row should be failed within
      // a few seconds, not the 30-60s a backend round-trip would take.
      await expect(failedRows(page)).toHaveCount(1, { timeout: 10_000 });
      await expect(completedRows(page)).toHaveCount(0);
      await expect(failedRows(page).first()).toContainText(/larger than the \d+ MB limit/i);

      // The gate must prevent any upload request from reaching the server.
      expect(uploadCalls).toBe(0);
    } finally {
      cleanup();
    }
  });

  test('all oversized files fail at frontend — zero upload requests', async ({ page }) => {
    let uploadCalls = 0;
    page.on('request', (req) => {
      if (sendsFiles(req)) uploadCalls += 1;
    });

    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    const { paths, cleanup } = writeOversizeFiles(realMaxBytes, 2, { prefix: 'cs-big' });
    try {
      await input!.setInputFiles(paths);
      await page.getByTestId('upload-sidebar-save').click();

      const tracker = page.getByTestId('upload-progress-tracker');
      await expect(tracker).toBeVisible({ timeout: 15_000 });

      await expect(failedRows(page)).toHaveCount(2, { timeout: 10_000 });
      await expect(completedRows(page)).toHaveCount(0);
      expect(uploadCalls).toBe(0);
    } finally {
      cleanup();
    }
  });

  test('mixed: oversized files fail at frontend, valid files upload to backend', async ({
    page,
  }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    // All files written to disk — Playwright does not allow mixing buffer
    // objects with path strings in a single setInputFiles call.
    const dir = mkdtempSync(join(tmpdir(), 'e2e-cs-mixed-'));
    writeFileSync(join(dir, 'cs-ok-0.pdf'), validPdfBuffer(256, 'cs-ok-0'));
    writeFileSync(join(dir, 'cs-ok-1.pdf'), validPdfBuffer(256, 'cs-ok-1'));
    writeFileSync(join(dir, 'cs-toobig.pdf'), validPdfBuffer(realMaxBytes + 1, 'cs-toobig'));
    try {
      await input!.setInputFiles([
        join(dir, 'cs-ok-0.pdf'),
        join(dir, 'cs-ok-1.pdf'),
        join(dir, 'cs-toobig.pdf'),
      ]);
      await page.getByTestId('upload-sidebar-save').click();

      const tracker = page.getByTestId('upload-progress-tracker');
      await expect(tracker).toBeVisible({ timeout: 15_000 });

      // The oversized file should fail almost instantly (client-side).
      // The 2 valid files proceed to the backend and complete normally.
      await expect(completedRows(page)).toHaveCount(2, { timeout: 60_000 });
      await expect(failedRows(page)).toHaveCount(1, { timeout: 10_000 });
      await expect(failedRows(page).first()).toContainText(/larger than the \d+ MB limit/i);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  test('client-side rejection shows the same error text as backend rejection', async ({
    page,
  }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    const { paths, cleanup } = writeOversizeFiles(realMaxBytes, 1, { prefix: 'cs-msg' });
    try {
      await input!.setInputFiles(paths);
      await page.getByTestId('upload-sidebar-save').click();

      const row = failedRows(page).first();
      await expect(row).toBeVisible({ timeout: 10_000 });

      // Must match the backend's phrasing: "This file is larger than the XX MB limit"
      const limitMB = Math.round(realMaxBytes / (1024 * 1024));
      await expect(row).toContainText(`larger than the ${limitMB} MB limit`);
    } finally {
      cleanup();
    }
  });
});

// ---------------------------------------------------------------------------
// Selection UI — folder hierarchy preview + compact "+" add buttons
// (no Save / backend upload required)
// ---------------------------------------------------------------------------

test.describe('Knowledge Base Upload — Selection Hierarchy UI', () => {
  test.describe.configure({ mode: 'serial' });

  let kbId: string;

  test.beforeAll(async ({ apiContext }) => {
    const kb = await createTestKb(apiContext, makeKbName('hierarchy-ui'));
    kbId = kb.id;
  });

  test.afterAll(async ({ apiContext }) => {
    await deleteTestKb(apiContext, kbId);
  });

  test('folder selection shows hierarchy with nested files and folders', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    const dir = mkdtempSync(join(tmpdir(), 'e2e-hier-'));
    mkdirSync(join(dir, 'docs'));
    writeFileSync(join(dir, 'root.pdf'), 'root');
    writeFileSync(join(dir, 'docs', 'nested.pdf'), 'nested');
    try {
      await page.getByTestId('upload-input-folder').setInputFiles(dir);

      const tree = page.getByTestId('upload-folder-tree');
      await expect(tree).toBeVisible({ timeout: 10_000 });

      // Root folder name is the temp dir basename; nested names must appear.
      await expect(page.getByTestId('upload-folder-tree-row').filter({ hasText: 'root.pdf' })).toBeVisible();
      await expect(page.getByTestId('upload-folder-tree-row').filter({ hasText: 'docs' })).toBeVisible();
      await expect(page.getByTestId('upload-folder-tree-row').filter({ hasText: 'nested.pdf' })).toBeVisible();

      await expect(
        page.locator('[data-testid="upload-folder-tree-row"][data-kind="file"][data-path="root.pdf"]'),
      ).toBeVisible();
      await expect(
        page.locator('[data-testid="upload-folder-tree-row"][data-kind="folder"][data-path="docs"]'),
      ).toBeVisible();
      await expect(
        page.locator(
          '[data-testid="upload-folder-tree-row"][data-kind="file"][data-path="docs/nested.pdf"]',
        ),
      ).toBeVisible();
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  test('removing a nested file via X updates the folder tree', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    const dir = mkdtempSync(join(tmpdir(), 'e2e-hier-rm-file-'));
    mkdirSync(join(dir, 'docs'));
    writeFileSync(join(dir, 'keep.pdf'), 'keep');
    writeFileSync(join(dir, 'docs', 'drop.pdf'), 'drop');
    try {
      await page.getByTestId('upload-input-folder').setInputFiles(dir);
      await expect(page.getByTestId('upload-folder-tree')).toBeVisible({ timeout: 10_000 });

      const dropRow = page.locator(
        '[data-testid="upload-folder-tree-row"][data-path="docs/drop.pdf"]',
      );
      await expect(dropRow).toBeVisible();
      await dropRow.getByTestId('upload-folder-tree-remove').click();

      await expect(dropRow).toHaveCount(0);
      await expect(
        page.locator('[data-testid="upload-folder-tree-row"][data-path="keep.pdf"]'),
      ).toBeVisible();
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  test('removing a subfolder via X removes all files under it', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    const dir = mkdtempSync(join(tmpdir(), 'e2e-hier-rm-folder-'));
    mkdirSync(join(dir, 'docs'));
    writeFileSync(join(dir, 'root.pdf'), 'root');
    writeFileSync(join(dir, 'docs', 'a.pdf'), 'a');
    writeFileSync(join(dir, 'docs', 'b.pdf'), 'b');
    try {
      await page.getByTestId('upload-input-folder').setInputFiles(dir);
      await expect(page.getByTestId('upload-folder-tree')).toBeVisible({ timeout: 10_000 });

      const docsRow = page.locator(
        '[data-testid="upload-folder-tree-row"][data-kind="folder"][data-path="docs"]',
      );
      await docsRow.getByTestId('upload-folder-tree-remove').click();

      await expect(docsRow).toHaveCount(0);
      await expect(
        page.locator('[data-testid="upload-folder-tree-row"][data-path="docs/a.pdf"]'),
      ).toHaveCount(0);
      await expect(
        page.locator('[data-testid="upload-folder-tree-row"][data-path="root.pdf"]'),
      ).toBeVisible();
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  test('after selecting files, dashed drop zone is replaced by compact + button', async ({
    page,
  }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    await expect(page.getByTestId('upload-input-file')).toBeAttached();
    await expect(page.getByTestId('upload-add-file-compact')).toHaveCount(0);

    await input!.setInputFiles(makeFiles(1, { prefix: 'compact-ui' }));

    await expect(page.getByTestId('upload-selected-file-row')).toHaveCount(1);
    await expect(page.getByTestId('upload-add-file-compact')).toBeVisible();
    // Large zone input is unmounted once files are selected.
    await expect(page.getByTestId('upload-input-file')).toHaveCount(0);
    await expect(page.getByTestId('upload-input-file-compact')).toBeAttached();
  });

  test('compact + button adds more files to the selection', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    await input!.setInputFiles(makeFiles(1, { prefix: 'compact-a' }));
    await expect(page.getByTestId('upload-selected-file-row')).toHaveCount(1);

    await page.getByTestId('upload-input-file-compact').setInputFiles(
      makeFiles(1, { prefix: 'compact-b' }),
    );
    await expect(page.getByTestId('upload-selected-file-row')).toHaveCount(2);
  });

  test('removing a selected file via X updates the file list', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    await input!.setInputFiles(makeFiles(2, { prefix: 'rm-file' }));
    await expect(page.getByTestId('upload-selected-file-row')).toHaveCount(2);

    const first = page.getByTestId('upload-selected-file-row').first();
    await first.getByTestId('upload-selected-file-remove').click();
    await expect(page.getByTestId('upload-selected-file-row')).toHaveCount(1);
  });

  test('after selecting a folder, compact folder + button appears', async ({ page }) => {
    const input = await openUploadSidebar(page, kbId);
    expect(input, 'Upload Data entry point should be available').not.toBeNull();

    const dir = mkdtempSync(join(tmpdir(), 'e2e-hier-compact-'));
    writeFileSync(join(dir, 'only.pdf'), 'only');
    try {
      await page.getByTestId('upload-input-folder').setInputFiles(dir);
      await expect(page.getByTestId('upload-folder-tree')).toBeVisible({ timeout: 10_000 });

      await expect(page.getByTestId('upload-add-folder-compact')).toBeVisible();
      await expect(page.getByTestId('upload-input-folder')).toHaveCount(0);
      await expect(page.getByTestId('upload-input-folder-compact')).toBeAttached();
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });
});
