/**
 * storage.spec.ts
 *
 * Workspace → Storage: an admin sees the current storage, a stored key never
 * reaches the page, and switching storage asks first. The settings API is mocked
 * with page.route(), so nothing is saved; the signed-in user must be an admin, as
 * for every workspace settings spec.
 */

import type { Page } from '@playwright/test';
import { test, expect } from '../fixtures/base.fixture';

const API = '/api/v1/configurationManager/storageConfig';
const PLACEHOLDER = '****************';

async function mockStorageApi(page: Page, current: Record<string, unknown>) {
  const posted: Record<string, unknown>[] = [];
  await page.route((url) => url.pathname.replace(/\/$/, '') === API, (route) => {
    const request = route.request();
    if (request.method() === 'GET') {
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(current) });
    }
    if (request.method() === 'POST') {
      posted.push(request.postDataJSON() as Record<string, unknown>);
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ message: 'ok' }) });
    }
    return route.fallback();
  });
  return posted;
}

test.describe('Workspace — storage settings (mocked API)', () => {
  test('keeps the stored S3 key pair without showing it', async ({ page }) => {
    const posted = await mockStorageApi(page, {
      storageType: 's3',
      s3Region: 'us-east-1',
      s3BucketName: 'acme-files',
      useIamRole: false,
      s3AccessKeyId: PLACEHOLDER,
      s3SecretAccessKey: PLACEHOLDER,
    });
    await page.goto('/workspace/storage/');

    await expect(page.getByText('acme-files')).toBeVisible();
    await expect(page.getByRole('radio', { name: 'Keep the stored access key pair' })).toBeChecked();
    await expect(page.getByLabel('Secret key (optional)')).toHaveCount(0);
    await page.getByRole('button', { name: 'Save', exact: true }).click();

    await expect.poll(() => posted.length).toBe(1);
    expect(posted[0]).toMatchObject({ s3AccessKeyId: PLACEHOLDER, s3SecretAccessKey: PLACEHOLDER, s3BucketName: 'acme-files' });
  });

  test('asks before moving new files to another storage', async ({ page }) => {
    const posted = await mockStorageApi(page, { storageType: 'local', mountName: 'PipesHub' });
    await page.goto('/workspace/storage/');

    await page.getByLabel('Provider type*').selectOption('s3');
    await page.getByLabel('Bucket*').fill('new-bucket');
    await page.getByLabel('Region*').selectOption('eu-west-1');
    await page.getByRole('button', { name: 'Save', exact: true }).click();

    await expect(page.getByText(/are not moved or copied/)).toBeVisible();
    expect(posted).toHaveLength(0);
    await page.getByRole('button', { name: 'Change storage', exact: true }).click();
    await expect.poll(() => posted.length).toBe(1);
  });
});
