/**
 * Choosing a private AI mode on Settings → AI Models, end to end.
 *
 * An admin with one local LLM (the integration stack's OpenAI-compatible stand-in, marked
 * "Runs on this network") and a local embedder opens the Mode row, picks Private · CPU, reads the
 * diff, applies it, sees the job finish and the card become current, and still sees it after a
 * reload. When the stream is lost before its last event, the dialog reads the stored mode and
 * reports it saved. The Advanced drawer is offered only when the contract has a setting something
 * reads for the mode; when it has one, a change there marks the mode Custom. Nothing is mocked but
 * the cut stream.
 *
 * Needs a stack started with PIPESHUB_PRIVATE_AI_MODES=true, the `web-fixtures` service
 * (WEB_FIXTURES_CONNECTOR_URL) and an embedder that counts as local (the built-in one, or a default
 * embedding model marked local). E2E_PRIVATE_AI_MODES=1 says the lane provides both: there a stack
 * without the switch, or a run without WEB_FIXTURES_CONNECTOR_URL, fails instead of skipping.
 */
import type { APIRequestContext } from '@playwright/test';
import * as fs from 'fs';
import * as path from 'path';
import { test, expect } from '../fixtures/api-context.fixture';

type OverrideSpec = { type: string; liveness?: string; min?: number; max?: number; modes: string | string[]; consumer?: string };
const CONTRACT = JSON.parse(
  fs.readFileSync(path.resolve(__dirname, '../../../lib/contracts/ai-mode/profiles.json'), 'utf-8'),
) as { overrides: Record<string, OverrideSpec> };
/** The settings the Advanced drawer offers for Private · CPU: not planned, and applying to it. */
const CPU_SETTINGS = Object.entries(CONTRACT.overrides).filter(
  ([, spec]) =>
    spec.consumer !== 'planned' &&
    (spec.modes === '*' || spec.modes === 'private' || (Array.isArray(spec.modes) && spec.modes.includes('cpu'))),
);
/** The ones this test can change: a number is typed in, a switch is set to Off. Other types stay untested here. */
const CPU_CHANGEABLE_SETTINGS = CPU_SETTINGS.filter(([, spec]) => spec.type === 'int' || spec.type === 'bool');
/** The drawer's liveness chips (workspace.aiModels.aiMode.liveness, English). */
const LIVENESS_CHIP: Record<string, string> = { live: 'Live', live_per_record: 'Per new record', restart: 'Restart', reindex: 'Reindex' };
const CPU_OFFERS_SETTINGS = CPU_SETTINGS.length > 0;

const FIXTURE_SITE = (process.env.WEB_FIXTURES_CONNECTOR_URL ?? 'http://web-fixtures:8080').replace(/\/$/, '');
const STAND_IN_ENDPOINT = `${FIXTURE_SITE}/__fixtures__/openai/v1/`;
const CM = '/api/v1/configurationManager';
const MODELS_API = `${CM}/ai-models`;
const AI_MODE_API = `${CM}/ai-mode`;

type AiModeStatus = {
  stored: { mode: string; overrides: Record<string, unknown>; contractVersion: number } | null;
  effective: { mode: string };
  privateModesAvailable: boolean;
  contractVersion: number;
  cards: Record<string, { state: string; reasons?: string[] }>;
};
type LlmModel = { modelKey: string; isDefault?: boolean; modelFriendlyName?: string };

async function readMode(api: APIRequestContext): Promise<AiModeStatus> {
  const res = await api.get(AI_MODE_API);
  expect(res.ok(), `GET /ai-mode failed: ${res.status()} ${await res.text()}`).toBe(true);
  return (await res.json()) as AiModeStatus;
}

async function listLlms(api: APIRequestContext): Promise<LlmModel[]> {
  const res = await api.get(`${MODELS_API}/llm`);
  expect(res.ok(), `listing LLMs failed: ${res.status()} ${await res.text()}`).toBe(true);
  return ((await res.json()) as { models?: LlmModel[] }).models ?? [];
}

/** Puts the stored mode back through the same preview → PUT the UI uses. */
async function applyMode(api: APIRequestContext, mode: string, overrides: Record<string, unknown>, contractVersion: number) {
  const preview = await api.post(`${AI_MODE_API}/preview`, { data: { mode, overrides, contractVersion } });
  expect(preview.ok(), `preview failed: ${preview.status()} ${await preview.text()}`).toBe(true);
  const { diffHash } = (await preview.json()) as { diffHash: string };
  const put = await api.put(AI_MODE_API, { data: { mode, overrides, contractVersion, confirmDiffHash: diffHash } });
  const text = await put.text();
  expect(put.status(), `PUT /ai-mode failed: ${text}`).toBe(200);
  expect(text, 'the job did not finish with done').toMatch(/event: done/);
}

/** The lane promises the switch and the stand-in model: a missing piece there is a failure, not a skip. */
const LANE_PROMISES_MODES = process.env.E2E_PRIVATE_AI_MODES === '1';

test.describe('AI mode', () => {
  // The tests share one org's mode, roles and models: one at a time even where the config runs files fully parallel.
  test.describe.configure({ mode: 'default' });
  test.skip(
    !LANE_PROMISES_MODES && !process.env.WEB_FIXTURES_CONNECTOR_URL,
    "needs the integration stack's web-fixtures service (WEB_FIXTURES_CONNECTOR_URL unset)",
  );

  let before: AiModeStatus;
  let priorDefault: string | undefined;
  let priorRoles: Record<string, unknown> | undefined;
  let modelKey: string | undefined;
  const friendlyName = `E2E Local ${Date.now().toString(36)}`;

  test.beforeEach(async ({ apiContext }) => {
    expect(
      !LANE_PROMISES_MODES || !!process.env.WEB_FIXTURES_CONNECTOR_URL,
      'E2E_PRIVATE_AI_MODES=1 needs WEB_FIXTURES_CONNECTOR_URL: the local model is served by web-fixtures',
    ).toBe(true);
    before = await readMode(apiContext);
    if (!before.privateModesAvailable) {
      expect(LANE_PROMISES_MODES, 'this lane promises PIPESHUB_PRIVATE_AI_MODES=true, but the stack has it off').toBe(false);
      test.skip(true, 'PIPESHUB_PRIVATE_AI_MODES is off on this stack');
    }
    priorDefault = (await listLlms(apiContext)).find((m) => m.isDefault)?.modelKey;
    const roles = await apiContext.get(`${MODELS_API}/roles`);
    expect(roles.ok(), `reading the model roles failed: ${roles.status()} ${await roles.text()}`).toBe(true);
    priorRoles = ((await roles.json()) as { modelRoles?: Record<string, unknown> }).modelRoles ?? {};
    // The tests pick Private · CPU from its card, which a stack already on CPU shows as current, without the button.
    if (before.effective.mode === 'cpu') await applyMode(apiContext, 'cloud', {}, before.contractVersion);

    const added = await apiContext.post(`${MODELS_API}/providers`, {
      data: {
        modelType: 'llm',
        provider: 'openAICompatible',
        configuration: { endpoint: STAND_IN_ENDPOINT, apiKey: 'fixture-key', model: 'e2e-local', modelFriendlyName: friendlyName },
        isMultimodal: false,
        isReasoning: false,
        isDefault: false,
        locality: 'local',
      },
      timeout: 120_000,
    });
    expect(added.ok(), `adding the local model failed: ${added.status()} ${await added.text()}`).toBe(true);
    modelKey = (await listLlms(apiContext)).find((m) => m.modelFriendlyName === friendlyName)?.modelKey;
    expect(modelKey, 'the local model was not saved').toBeTruthy();
  });

  test.afterEach(async ({ apiContext }) => {
    if (!before?.privateModesAvailable) return;
    const now = await readMode(apiContext);
    const target = before.stored?.mode ?? 'cloud';
    if (now.stored?.mode !== target || JSON.stringify(now.stored?.overrides ?? {}) !== JSON.stringify(before.stored?.overrides ?? {})) {
      await applyMode(apiContext, target, before.stored?.overrides ?? {}, now.contractVersion);
    }
    // A preset re-points roles and defaults and switching back does not undo that (by design). The roles go back
    // before the model is deleted: deleting it would otherwise drop every role the preset moved onto it.
    if (priorRoles) {
      const restored = await apiContext.put(`${MODELS_API}/roles`, { data: { roles: priorRoles } });
      expect(restored.ok(), `restoring the model roles failed: ${restored.status()} ${await restored.text()}`).toBe(true);
      priorRoles = undefined;
    }
    if (priorDefault && (await listLlms(apiContext)).find((m) => m.isDefault)?.modelKey !== priorDefault) {
      const restored = await apiContext.put(`${MODELS_API}/default/llm/${priorDefault}`);
      expect(restored.ok(), `restoring the default model failed: ${restored.status()} ${await restored.text()}`).toBe(true);
    }
    if (modelKey) {
      const removed = await apiContext.delete(`${MODELS_API}/providers/llm/${modelKey}`);
      expect(removed.ok(), `deleting the local model failed: ${removed.status()} ${await removed.text()}`).toBe(true);
      modelKey = undefined;
    }
  });

  test('an admin switches to Private · CPU, sees the diff and progress, and it sticks', async ({ page }) => {
    test.setTimeout(300_000);
    await page.goto('/workspace/ai-models/');

    const section = page.getByTestId('ai-mode-section');
    await expect(section).toBeVisible();
    const cpu = page.getByTestId('ai-mode-card-cpu');
    await expect(cpu, 'the CPU card is not available: check the embedder counts as local').toContainText('Available');
    await expect(cpu).toContainText('Every AI call stays on models you mark as local.');
    // Web search is not yet defaulted by the mode: the card must not say it is.
    await expect(cpu).not.toContainText('Web search');

    await cpu.getByRole('button', { name: 'Use this mode' }).click();
    const dialog = page.getByRole('dialog', { name: 'Switch to Private · CPU' });
    await expect(dialog).toBeVisible();
    await expect(dialog.getByTestId('ai-mode-diff')).toBeVisible({ timeout: 60_000 });
    await expect(dialog).toContainText('Applies to new requests within 30 seconds.');

    // The job health-checks the local model before it saves: on a CPU that can take minutes.
    const put = page.waitForResponse((r) => r.request().method() === 'PUT' && r.url().endsWith(AI_MODE_API), { timeout: 240_000 });
    await dialog.getByRole('button', { name: 'Apply' }).click();
    expect((await put).status()).toBe(200);
    await expect(dialog).toContainText('Private · CPU is now the AI mode.', { timeout: 240_000 });
    await dialog.getByRole('button', { name: 'Close' }).click();

    await expect(page.getByTestId('ai-mode-card-cpu')).toContainText('Current');
    await expect(page.getByTestId('ai-mode-effective')).toContainText('Current mode: Private · CPU');

    await page.reload();
    await expect(page.getByTestId('ai-mode-card-cpu')).toContainText('Current');
    await expect(page.getByTestId('ai-mode-effective')).toContainText('Current mode: Private · CPU');
  });

  test('the Advanced drawer is offered only when the contract has a setting for the mode, and a change marks Custom', async ({
    page,
    apiContext,
  }) => {
    test.setTimeout(300_000);
    await applyMode(apiContext, 'cpu', {}, before.contractVersion);
    await page.goto('/workspace/ai-models/');
    await expect(page.getByTestId('ai-mode-effective')).toContainText('Current mode: Private · CPU');
    await expect(page.getByTestId('ai-mode-effective')).not.toContainText('Custom');

    const advanced = page.getByTestId('ai-mode-section').getByRole('button', { name: 'Advanced' });
    if (!CPU_OFFERS_SETTINGS) {
      // Every setting is planned (nothing reads it yet): no entry point to an empty drawer.
      await expect(advanced).toHaveCount(0);
      return;
    }
    expect(CPU_CHANGEABLE_SETTINGS.length, 'the contract offers settings but none this test can change (a number or a switch)').toBeGreaterThan(0);
    const [key, spec] = CPU_CHANGEABLE_SETTINGS[0];
    const value = spec.type === 'int' ? (spec.min ?? 1) : false;

    await advanced.click();
    const row = page.getByTestId(`ai-mode-override-${key}`);
    // The chip names how the setting takes effect: a per-record setting reads "Per new record", not "Live".
    await expect(row).toContainText(LIVENESS_CHIP[spec.liveness ?? 'live'] ?? (spec.liveness as string));
    if (spec.type === 'int') {
      await row.getByRole('textbox').fill(String(value));
    } else {
      // A switch: choose Off explicitly, so the stored override is false whatever the default is.
      await row.getByRole('combobox').click();
      await page.getByRole('option', { name: 'Off', exact: true }).click();
    }
    await page.getByRole('button', { name: 'Review changes' }).click();

    const dialog = page.getByRole('dialog', { name: 'Switch to Private · CPU' });
    await expect(dialog.getByTestId('ai-mode-diff')).toBeVisible({ timeout: 60_000 });
    await dialog.getByRole('button', { name: 'Apply' }).click();
    await expect(dialog).toContainText('Private · CPU is now the AI mode.', { timeout: 240_000 });
    await dialog.getByRole('button', { name: 'Close' }).click();

    await expect(page.getByTestId('ai-mode-effective')).toContainText('Custom');
    expect((await readMode(apiContext)).stored?.overrides).toEqual({ [key]: value });
  });

  test('a stream lost before it reports shows the saved mode once the page has checked', async ({ page }) => {
    test.setTimeout(300_000);
    // The job runs to the end on the server, but the browser never sees its last event.
    await page.route(`**${AI_MODE_API}`, async (route) => {
      if (route.request().method() !== 'PUT') return route.fallback();
      const response = await route.fetch({ timeout: 240_000 });
      const body = (await response.text()).replace(/event: done[\s\S]*$/, '');
      // The page may have given up first (its idle watchdog): then there is no one to answer.
      await route.fulfill({ response, body }).catch(() => undefined);
    });
    await page.goto('/workspace/ai-models/');

    const cpu = page.getByTestId('ai-mode-card-cpu');
    await expect(cpu, 'the CPU card is not available: check the embedder counts as local').toContainText('Available');
    await cpu.getByRole('button', { name: 'Use this mode' }).click();
    const dialog = page.getByRole('dialog', { name: 'Switch to Private · CPU' });
    await expect(dialog.getByTestId('ai-mode-diff')).toBeVisible({ timeout: 60_000 });
    await dialog.getByRole('button', { name: 'Apply' }).click();

    // Never "not saved" from a lost stream alone: the dialog reads what is stored.
    await expect(dialog).toContainText('Private · CPU is now the AI mode.', { timeout: 240_000 });
    await expect(dialog).not.toContainText('not in effect');
    await dialog.getByRole('button', { name: 'Close' }).click();
    await expect(page.getByTestId('ai-mode-card-cpu')).toContainText('Current');

    await page.reload();
    await expect(page.getByTestId('ai-mode-effective')).toContainText('Current mode: Private · CPU');
  });
});
