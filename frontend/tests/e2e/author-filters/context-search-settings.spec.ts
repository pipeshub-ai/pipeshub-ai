/** Genuine Workspace UI with the existing signed-in shell and synthetic settings API. */
import { test, expect, type Page } from '@playwright/test';
import { serveChatShell, json } from './support/chat-shell';

const API = '/api/v1/configurationManager/web-search';

async function setup(page: Page, language: string) {
  await serveChatShell(page, 'light');
  await page.addInitScript((lng) => {
    localStorage.setItem('i18nextLng', lng);
    localStorage.setItem('pipeshub-lang-state', JSON.stringify({ state: { language: lng }, version: 0 }));
  }, language);
  const providers = [{ providerKey: 'key-serper', provider: 'serper', configuration: { apiKey: '********' }, isDefault: true }];
  const posted: unknown[] = [];
  await page.route(`**${API}**`, async (route) => {
    if (route.request().method() === 'POST') {
      const body = route.request().postDataJSON();
      posted.push(body);
      providers.push({ providerKey: 'key-context', provider: 'context', configuration: { apiKey: '********' }, isDefault: false });
      return json(route, { status: 'success' });
    }
    return json(route, { status: 'success', providers, configured: true, enabled: true, inherited: false, settings: { includeImages: false, maxImages: 3 } });
  });
  await page.goto('/workspace/web-search/');
  return { providers, posted };
}

test('Context key instructions follow the selected language', async ({ page }, testInfo) => {
  await setup(page, 'es-ES');
  await page.getByRole('button', { name: /Context.dev/ }).click();
  await expect(page.getByPlaceholder('Introduce tu clave API de Context.dev')).toBeVisible();
  await expect(page.getByText('Obtén tu clave API en https://www.context.dev/dashboard/api-keys')).toBeVisible();
  await expect(page.getByText('Clave API', { exact: true })).toBeVisible();
  await testInfo.attach('context-localized-form', { body: await page.screenshot(), contentType: 'image/png' });
});

test('saving Context beside an existing default preserves explicit selection', async ({ page }, testInfo) => {
  const { providers, posted } = await setup(page, 'en-US');
  await page.getByRole('button', { name: 'Configure: Context.dev' }).click();
  await expect(page.getByText('If this is the first configured search provider, Context.dev becomes the default. It is used only when selected by an agent or as the workspace default.')).toBeVisible();
  await page.getByPlaceholder('Enter your Context.dev API key').fill('synthetic-context-browser-key');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.getByText('Context.dev is now configured. Click "Set as default" to start using it.')).toBeVisible();
  expect(posted).toEqual([{ provider: 'context', configuration: { apiKey: 'synthetic-context-browser-key' }, isDefault: false }]);
  expect(providers.find((provider) => provider.isDefault)?.provider).toBe('serper');
  await testInfo.attach('context-saved-fallback-notice', { body: await page.screenshot(), contentType: 'image/png' });
});


test('Context German configuration addresses administrators formally', async ({ page }, testInfo) => {
  await setup(page, 'de-DE');
  await page.getByRole('button', { name: /Context.dev/ }).click();
  await expect(page.getByPlaceholder('Geben Sie Ihren Context.dev-API-Schlüssel ein')).toBeVisible();
  await expect(page.getByText('Ihren API-Schlüssel finden Sie unter https://www.context.dev/dashboard/api-keys')).toBeVisible();
  await expect(page.getByText('Wenn Context.dev der erste konfigurierte Suchanbieter ist, wird es zum Standardanbieter. Es wird nur verwendet, wenn ein Agent es auswählt oder es als Standard im Arbeitsbereich festgelegt ist.')).toBeVisible();
  await page.getByPlaceholder('Geben Sie Ihren Context.dev-API-Schlüssel ein').fill('synthetic-context-browser-key');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.getByText('Context.dev is now configured. Click "Set as default" to start using it.')).toBeVisible();
  await testInfo.attach('context-formal-german-form', { body: await page.screenshot(), contentType: 'image/png' });
});
