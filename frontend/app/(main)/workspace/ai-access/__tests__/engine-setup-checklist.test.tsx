/**
 * ENGINE-SETUP in AI settings: while coding engines are not ready an admin reads every check at once, each failing
 * one with its own fix, and Re-check asks the server anew and updates the rows in place. Once every check passes the
 * checklist folds to one green line above the default-engine picker and the auto-route switch. One card per engine
 * says Ready, Needs setup (naming the checks) or Off for your org.
 */
import React from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { apiClient } from '@/lib/api';
import { i18n } from '@/lib/i18n';
import { useToastStore } from '@/lib/store/toast-store';
import { OrgCodingEngine } from '../components/org-coding-engine';
import { ENGINES_GUIDE_URL } from '../../ai-accounts/engine-setup';

vi.mock('@/lib/api', () => ({
  apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

type Json = Record<string, unknown>;

const ENGINES = ['opencode', 'codex', 'claude_code'];
const each = (state: string, over: Record<string, string> = {}) =>
  ENGINES.map((kind) => ({ kind, state: over[kind] ?? state }));

/** An admin's setup answer: every check ok unless a test says otherwise. */
const setupOf = (checks: Record<string, Json> = {}, readyEngines: string[] = []): Json => ({
  ready: false,
  readyEngines,
  checks: [
    { id: 'engine_sandbox', state: 'ok', ...checks.engine_sandbox },
    { id: 'engine_runs', state: 'ok', ...checks.engine_runs },
    { id: 'isolation', state: 'ok', engines: each('ok'), ...checks.isolation },
    { id: 'images', state: 'ok', engines: each('ok'), ...checks.images },
    { id: 'models', state: 'ok', engines: each('ok'), ...checks.models },
    { id: 'labs', state: 'ok', ...checks.labs },
  ],
});

const NOT_READY = setupOf({
  engine_runs: { state: 'action_needed', fix: { kind: 'server_command', value: './install.sh --enable-engines' } },
  isolation: { state: 'unknown', engines: each('unknown') },
  models: {
    state: 'action_needed',
    engines: each('ok', { claude_code: 'action_needed' }),
    fix: { kind: 'app_link', value: '/workspace/ai-models' },
  },
});

let view: Json;
const gets: Array<{ url: string; config: unknown }> = [];

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});

beforeEach(() => {
  gets.length = 0;
  view = {
    engines: [
      { kind: 'opencode', available: false, reason: { code: 'ENGINE_RUNS_OFF' } },
      { kind: 'codex', available: false, reason: { code: 'ENGINE_RUNS_OFF' } },
      { kind: 'claude_code', available: false, reason: { code: 'ENGINE_UNAVAILABLE' }, version: '2.1.3' },
    ],
    orgDefault: null,
    choice: 'org_default',
    autoRoute: true,
    setup: NOT_READY,
  };
  vi.mocked(apiClient.get).mockImplementation(async (url: string, config?: unknown) => {
    gets.push({ url, config });
    return { data: view };
  });
  vi.mocked(apiClient.put).mockImplementation(async (_url: string, body?: unknown) => {
    const { setup: _setup, ...rest } = view;
    const next = { ...rest, ...(body as Json) };
    return { data: 'defaultEngine' in (body as Json) ? { ...next, orgDefault: (body as Json).defaultEngine } : next };
  });
  useToastStore.setState({ toasts: [] });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const renderPage = () => render(<Theme><OrgCodingEngine /></Theme>);
const row = (id: string) => screen.getByTestId(`engine-setup-check-${id}`);

describe('ES-UI: the setup checklist (admins)', () => {
  it('ES-UI-1: every check is listed at once, with its mark and the count of those ready', async () => {
    renderPage();
    await screen.findByTestId('engine-setup-checklist');
    expect(screen.getAllByTestId(/^engine-setup-check-/).map((r) => r.getAttribute('data-state'))).toEqual([
      'ok',
      'action_needed',
      'unknown',
      'ok',
      'action_needed',
      'ok',
    ]);
    expect(screen.getByTestId('engine-setup-count').textContent).toBe('3 of 6 ready');
  });

  it('ES-UI-2: an ok check says nothing is missing and carries no fix', async () => {
    renderPage();
    await screen.findByTestId('engine-setup-checklist');
    const ok = row('engine_sandbox');
    expect(within(ok).getByRole('img', { name: 'Passes' })).toBeTruthy();
    expect(ok.textContent).toBe('check_circleEngine sandbox');
    expect(within(ok).queryByRole('button')).toBeNull();
  });

  it('ES-UI-3: a server fix shows the command and copies it', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    renderPage();
    await screen.findByTestId('engine-setup-checklist');
    const failing = row('engine_runs');
    expect(within(failing).getByRole('img', { name: 'Needs action' })).toBeTruthy();
    expect(failing.textContent).toContain('No worker on this server runs coding engines.');
    expect(failing.textContent).toContain('./install.sh --enable-engines');
    fireEvent.click(within(failing).getByRole('button', { name: /Copy command/ }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('./install.sh --enable-engines'));
  });

  it('ES-UI-4: an in-app fix is a button to that page, naming the engines it is missing for', async () => {
    renderPage();
    await screen.findByTestId('engine-setup-checklist');
    const models = row('models');
    expect(models.textContent).toContain("None of your organization's AI models can be used by: Claude Code.");
    expect(within(models).getByRole('link', { name: 'Add model' }).getAttribute('href')).toBe('/workspace/ai-models');
  });

  it('ES-UI-5: Labs off reads Turn on, and a guide fix is a link', async () => {
    view = {
      ...view,
      setup: setupOf({
        labs: { state: 'action_needed', fix: { kind: 'app_link', value: '/workspace/labs' } },
        engine_sandbox: { state: 'action_needed', fix: { kind: 'doc_link', value: 'https://example.test/guide#gvisor' } },
      }),
    };
    renderPage();
    await screen.findByTestId('engine-setup-checklist');
    expect(within(row('labs')).getByRole('link', { name: 'Turn on' }).getAttribute('href')).toBe('/workspace/labs');
    expect(within(row('engine_sandbox')).getByRole('link', { name: 'Read the guide' }).getAttribute('href')).toBe(
      'https://example.test/guide#gvisor',
    );
  });

  it('ES-UI-6: unknown is neither ok nor a failure: its own mark, no fix, and a word to re-check', async () => {
    renderPage();
    await screen.findByTestId('engine-setup-checklist');
    const unknown = row('isolation');
    expect(within(unknown).getByRole('img', { name: "Couldn't be checked" })).toBeTruthy();
    expect(unknown.textContent).toContain("Couldn't be checked right now. Re-check to try again.");
    expect(unknown.textContent).not.toContain("This isn't a failure");
    expect(within(unknown).queryByRole('button')).toBeNull();
    expect(within(unknown).queryByRole('link')).toBeNull();
  });

  it('ES-UI-7: Re-check reads the view with ?fresh=1 and updates the row in place', async () => {
    renderPage();
    await screen.findByTestId('engine-setup-checklist');
    expect(row('engine_runs').getAttribute('data-state')).toBe('action_needed');
    view = { ...view, setup: setupOf({ isolation: { state: 'unknown', engines: each('unknown') } }) };
    fireEvent.click(screen.getByTestId('engine-setup-recheck'));
    await waitFor(() => expect(row('engine_runs').getAttribute('data-state')).toBe('ok'));
    expect(gets.at(-1)?.config).toMatchObject({ params: { fresh: '1' } });
    expect(gets.slice(0, -1).every((g) => (g.config as { params?: unknown }).params === undefined)).toBe(true);
    // In place: the checklist never went back to "loading".
    expect(screen.queryByRole('status', { name: /Loading/ })).toBeNull();
    expect(screen.getByTestId('engine-setup-count').textContent).toBe('5 of 6 ready');
  });

  it('ES-UI-8: a Re-check that fails says so and keeps the rows', async () => {
    renderPage();
    await screen.findByTestId('engine-setup-checklist');
    vi.mocked(apiClient.get).mockRejectedValueOnce({ statusCode: 503, message: 'down' });
    fireEvent.click(screen.getByTestId('engine-setup-recheck'));
    expect((await screen.findByRole('alert')).textContent).toContain("couldn't be run again");
    expect(row('engine_runs').getAttribute('data-state')).toBe('action_needed');
  });

  it('ES-UI-9: every check passing folds to one green line; the picker and auto-route stay as they were', async () => {
    view = {
      ...view,
      engines: ENGINES.map((kind) => ({ kind, available: true })),
      setup: { ...setupOf(), ready: true, readyEngines: ['opencode', 'codex'] },
    };
    renderPage();
    const line = await screen.findByTestId('engine-setup-ready');
    expect(line.textContent).toContain('Coding engines are ready: opencode and Codex');
    expect(screen.queryByTestId('engine-setup-checklist')).toBeNull();
    expect(screen.getByRole('combobox', { name: 'Default coding engine for the org' })).toBeTruthy();
    expect(screen.getByTestId('org-auto-route')).toBeTruthy();
    fireEvent.click(within(line).getByRole('button', { name: 'Show checks' }));
    expect(screen.getByTestId('engine-setup-checklist')).toBeTruthy();
  });

  it('ES-UI-10: saving the default keeps the checklist (a save answers no setup)', async () => {
    view = { ...view, engines: ENGINES.map((kind) => ({ kind, available: true })) };
    renderPage();
    const select = await screen.findByRole('combobox', { name: 'Default coding engine for the org' });
    fireEvent.change(select, { target: { value: 'codex' } });
    await waitFor(() => expect((select as HTMLSelectElement).value).toBe('codex'));
    expect(screen.getByTestId('engine-setup-checklist')).toBeTruthy();
  });

  it('ES-UI-12: a Re-check that answers after a save keeps the saved setting and still brings its checks', async () => {
    view = { ...view, engines: ENGINES.map((kind) => ({ kind, available: true })) };
    renderPage();
    const select = await screen.findByRole('combobox', { name: 'Default coding engine for the org' });
    // The re-check is answered only after the save: with the setting as it was when it was asked (no default).
    let answer: (value: { data: Json }) => void = () => undefined;
    const asked = { ...view, setup: setupOf({ isolation: { state: 'unknown', engines: each('unknown') } }) };
    vi.mocked(apiClient.get).mockImplementationOnce(async (url: string, config?: unknown) => {
      gets.push({ url, config });
      return new Promise((resolve) => (answer = resolve));
    });
    fireEvent.click(screen.getByTestId('engine-setup-recheck'));
    await waitFor(() => expect(gets.at(-1)?.config).toMatchObject({ params: { fresh: '1' } }));
    fireEvent.change(select, { target: { value: 'codex' } });
    await waitFor(() => expect((select as HTMLSelectElement).value).toBe('codex'));
    answer({ data: asked });
    await waitFor(() => expect(row('engine_runs').getAttribute('data-state')).toBe('ok'));
    expect((screen.getByRole('combobox', { name: 'Default coding engine for the org' }) as HTMLSelectElement).value).toBe('codex');
  });

  it('ES-UI-11: with the checklist there, the picker drops its own install lines', async () => {
    renderPage();
    await screen.findByTestId('engine-setup-checklist');
    expect(screen.queryByTestId('engine-runs-off')).toBeNull();
    expect(screen.queryByTestId('engine-not-installed-claude_code')).toBeNull();
  });

  it('ES-UI-13: code execution off is not set up: its own line and fix, the checks waiting on it say so, and no row asks for a re-check', async () => {
    const waits = { state: 'action_needed', reasonCode: 'needs_engine_sandbox' };
    view = {
      ...view,
      setup: setupOf({
        engine_sandbox: {
          state: 'action_needed',
          reasonCode: 'code_execution_off',
          fix: { kind: 'server_command', value: './install.sh --reconfigure' },
        },
        engine_runs: waits,
        isolation: { ...waits, engines: each('action_needed') },
        images: { ...waits, engines: each('action_needed') },
      }),
    };
    renderPage();
    await screen.findByTestId('engine-setup-checklist');
    const sandbox = row('engine_sandbox');
    expect(sandbox.getAttribute('data-state')).toBe('action_needed');
    expect(sandbox.textContent).toContain('Code execution is off on this server, so coding engines have no sandbox.');
    // The same line sits above an admin's command and anyone else's guide link.
    expect(sandbox.textContent).toContain('Follow the fix below to turn it on');
    expect(sandbox.textContent).not.toContain('command below');
    expect(sandbox.textContent).toContain('./install.sh --reconfigure');
    for (const id of ['engine_runs', 'isolation', 'images']) {
      expect(row(id).textContent).toContain('Needs the engine sandbox first.');
      expect(within(row(id)).queryByRole('button')).toBeNull();
      expect(within(row(id)).queryByRole('link')).toBeNull();
    }
    expect(screen.getByTestId('engine-setup-checklist').textContent).not.toMatch(/Re-check to try again/);
    expect(screen.getByTestId('engine-setup-count').textContent).toBe('2 of 6 ready');
  });

  it('ES-UI-14: a server that runs code without the broker says so, not that code execution is off', async () => {
    view = {
      ...view,
      setup: setupOf({
        engine_sandbox: {
          state: 'action_needed',
          reasonCode: 'no_sandbox_broker',
          fix: { kind: 'doc_link', value: 'https://example.test/guide#turning-the-harness-on' },
        },
      }),
    };
    renderPage();
    await screen.findByTestId('engine-setup-checklist');
    const sandbox = row('engine_sandbox');
    expect(sandbox.textContent).toContain('This server runs code without the sandbox broker, and coding engines need it.');
    expect(sandbox.textContent).not.toContain('Code execution is off');
    expect(within(sandbox).getByRole('link', { name: 'Read the guide' })).toBeTruthy();
  });

  it('ES-UI-15: an unreachable broker is a passing outage: it names the broker, offers a re-check, and says how engines are first turned on', async () => {
    const unreachable = { state: 'unknown', reasonCode: 'broker_unreachable' };
    view = {
      ...view,
      setup: setupOf({
        engine_sandbox: unreachable,
        isolation: { ...unreachable, engines: each('unknown') },
      }),
    };
    renderPage();
    await screen.findByTestId('engine-setup-checklist');
    const sandbox = row('engine_sandbox');
    expect(sandbox.getAttribute('data-state')).toBe('unknown');
    expect(sandbox.textContent).toContain("Couldn't reach the sandbox broker. Re-check to try again.");
    expect(sandbox.textContent).toContain('./install.sh --enable-engines');
    expect(within(sandbox).queryByRole('button')).toBeNull();
    expect(row('isolation').textContent).toContain("Couldn't reach the sandbox broker. Re-check to try again.");
    expect(row('isolation').textContent, 'the install hint once').not.toContain('./install.sh');
  });
});

describe('ES-CARD: one card per engine', () => {
  it('ES-CARD-1: Ready, Needs setup (naming its checks) and Off for your org', async () => {
    view = {
      ...view,
      engines: [
        { kind: 'opencode', available: true },
        { kind: 'codex', available: false, reason: { code: 'ORG_POLICY_REFUSED' } },
        { kind: 'claude_code', available: false, reason: { code: 'ENGINE_UNAVAILABLE' }, version: '2.1.3' },
      ],
      setup: setupOf(
        {
          images: {
            state: 'action_needed',
            engines: each('ok', { claude_code: 'action_needed' }),
            fix: { kind: 'server_command', value: './install.sh --enable-engines' },
          },
        },
        ['opencode', 'codex'],
      ),
    };
    renderPage();
    await screen.findByTestId('engine-cards');
    const card = (kind: string) => screen.getByTestId(`engine-card-${kind}`);
    expect(card('opencode').getAttribute('data-state')).toBe('ready');
    expect(card('opencode').textContent).toContain('Ready');
    expect(card('codex').getAttribute('data-state')).toBe('off_for_org');
    expect(card('codex').textContent).toContain('Off for your org');
    expect(card('claude_code').getAttribute('data-state')).toBe('needs_setup');
    expect(card('claude_code').textContent).toContain('Needs setup');
    expect(card('claude_code').textContent).toContain('Needs: Engine images');
    expect(card('claude_code').textContent).toContain('Version 2.1.3');
  });

  it('ES-CARD-2: an org-wide check not ok names itself on every card', async () => {
    renderPage();
    await screen.findByTestId('engine-cards');
    expect(screen.getByTestId('engine-card-opencode').textContent).toContain('Needs: Engine runs, Sandbox isolation');
  });

  it('ES-CARD-5: checks every engine needs are named once, not on each row', async () => {
    view = { ...view, setup: setupOf({ engine_runs: { state: 'unknown' } }) };
    renderPage();
    const rows = await screen.findByTestId('engine-cards');
    expect(rows.textContent).not.toContain('Needs: ');
    expect(screen.getAllByText('Needs: Engine runs')).toHaveLength(1);
  });

  it("ES-CARD-3: Claude Code's card explains its own binary and links the admin guide", async () => {
    renderPage();
    await screen.findByTestId('engine-cards');
    const claude = screen.getByTestId('engine-card-claude_code');
    expect(claude.textContent).toContain('your own claude binary');
    expect(within(claude).getByRole('link', { name: 'Admin guide' }).getAttribute('href')).toBe(ENGINES_GUIDE_URL);
  });

  it('ES-CARD-4: an ACP engine without a signed profile sits in a collapsed group', async () => {
    view = {
      ...view,
      engines: [
        ...(view.engines as Json[]),
        { kind: 'acp-gemini', available: false, reason: { code: 'ENGINE_UNAVAILABLE', reasonCode: 'engine_profile_untrusted' } },
      ],
      setup: setupOf({
        images: {
          state: 'action_needed',
          engines: [...each('ok'), { kind: 'acp-gemini', state: 'action_needed' }, { kind: 'acp-opencode', state: 'action_needed' }],
        },
      }),
    };
    renderPage();
    await screen.findByTestId('engine-cards');
    expect(screen.queryByTestId('engine-card-acp-gemini')).toBeNull();
    expect(screen.queryByTestId('engine-cards-unavailable')).toBeNull();
    const toggle = screen.getByTestId('engine-cards-unavailable-toggle');
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    fireEvent.click(toggle);
    const group = screen.getByTestId('engine-cards-unavailable');
    expect(group.textContent).toContain('Gemini');
    expect(group.textContent).toContain('opencode');
  });
});
