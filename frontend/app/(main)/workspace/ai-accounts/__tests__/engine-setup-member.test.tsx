/**
 * ENGINE-SETUP for everyone who is not an admin: while engines are not set up, the coding-engine picker and the
 * chat's `/engine` picker say one sentence that sends them to their admin (no commands, no causes), and a run or
 * admission that fails on setup ends with that same sentence. An admin is sent to the checklist instead.
 */
import React from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { apiClient } from '@/lib/api';
import { i18n } from '@/lib/i18n';
import { MyCodingEngine } from '../components/my-coding-engine';
import { EngineBody } from '@/app/(main)/chat/components/message-area/sandbox-result-rows';
import { admissionRefusalText, runErrorText } from '@/app/(main)/chat/harness-errors';
import type { BuiltinResult, BuiltinRow } from '@/app/(main)/chat/builtin-results';

const who = vi.hoisted(() => ({ isAdmin: false }));

vi.mock('@/lib/api', () => ({
  apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));
vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: { isAdmin: boolean }) => unknown) => selector({ isAdmin: who.isAdmin }),
  selectIsAdmin: (s: { isAdmin: boolean }) => s.isAdmin,
}));

const SENTENCE = "Coding engines aren't set up yet. Your admin can finish setup in AI settings.";
const LOCALES = ['en-US', 'en-IN', 'de-DE', 'es-ES', 'hi-IN', 'ko-KR', 'zh-CN', 'zh-SG', 'zh-TW', 'cs-CZ'];

/** What a member's view carries: guides where an admin's has commands. */
const MEMBER_SETUP = {
  ready: false,
  readyEngines: [],
  checks: [
    { id: 'engine_sandbox', state: 'ok' },
    {
      id: 'engine_runs',
      state: 'action_needed',
      fix: { kind: 'doc_link', value: 'https://example.test/admin-guide.md#turning-the-harness-on' },
    },
    { id: 'isolation', state: 'ok', engines: [{ kind: 'codex', state: 'ok' }] },
    { id: 'images', state: 'ok', engines: [{ kind: 'codex', state: 'ok' }] },
    { id: 'models', state: 'ok', engines: [{ kind: 'codex', state: 'ok' }] },
    { id: 'labs', state: 'ok' },
  ],
};

let view: Record<string, unknown>;

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});

beforeEach(() => {
  who.isAdmin = false;
  view = {
    engines: [
      { kind: 'codex', available: false, reason: { code: 'ENGINE_RUNS_OFF' } },
      { kind: 'claude_code', available: false, reason: { code: 'ENGINE_UNAVAILABLE' }, version: '2.1.3' },
    ],
    orgDefault: null,
    choice: 'org_default',
    setup: MEMBER_SETUP,
  };
  vi.mocked(apiClient.get).mockImplementation(async () => ({ data: view }));
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const settings = () => render(<Theme><MyCodingEngine /></Theme>);

describe('ES-MEM: what a member reads while engines are not set up', () => {
  it('ES-MEM-1: My AI accounts says the one sentence, with no command, cause or link', async () => {
    settings();
    const note = await screen.findByTestId('engine-setup-member');
    expect(note.textContent).toBe(SENTENCE);
    const section = note.closest('section') ?? document.body;
    expect(section.textContent).not.toMatch(/install\.sh|HARNESS_ENGINE_RUNS|build\.sh|turned off on this server|Not installed/);
    expect(within(note).queryByRole('link')).toBeNull();
    expect(screen.queryByTestId('engine-setup-admin')).toBeNull();
  });

  it('ES-MEM-2: a greyed engine reads "Not set up yet", not the server-side cause', async () => {
    settings();
    const select = await screen.findByRole('combobox');
    const codex = within(select).getByRole('option', { name: /Codex/ });
    expect(codex.textContent).toBe('Codex – Not set up yet');
  });

  it('ES-MEM-3: an admin is sent to the checklist in AI settings instead', async () => {
    who.isAdmin = true;
    settings();
    const note = await screen.findByTestId('engine-setup-admin');
    expect(within(note).getByRole('link', { name: 'Finish setup in AI settings' }).getAttribute('href')).toBe(
      '/workspace/ai-access#engine-setup',
    );
    expect(screen.queryByTestId('engine-setup-member')).toBeNull();
  });

  it('ES-MEM-4: set up, a member reads no setup sentence', async () => {
    view = { ...view, engines: [{ kind: 'codex', available: true }], setup: { ...MEMBER_SETUP, ready: true, readyEngines: ['codex'] } };
    settings();
    await screen.findByRole('combobox');
    expect(screen.queryByTestId('engine-setup-member')).toBeNull();
  });
});

describe('ES-CHAT: the chat says the same sentence', () => {
  const engineResult = (over: Partial<Extract<BuiltinResult, { kind: 'engine' }>> = {}): Extract<BuiltinResult, { kind: 'engine' }> => ({
    kind: 'engine',
    session: { sessionId: 's1' },
    options: [{ kind: 'codex', available: false, reason: 'engine_runs_off' }],
    none: true,
    current: null,
    myDefault: 'none',
    running: false,
    setupPending: true,
    ...over,
  });
  const row = { id: 'r1' } as BuiltinRow;

  it('ES-CHAT-1: the /engine picker tells a member to ask their admin, without the cause', () => {
    render(<Theme><EngineBody result={engineResult()} row={row} rowKey="k" /></Theme>);
    expect(screen.getByTestId('engine-setup-member').textContent).toBe(SENTENCE);
    expect(screen.getByTestId('sandbox-engine').textContent).not.toContain('turned off on this server');
  });

  it('ES-CHAT-2: an admin gets the way to the checklist', () => {
    who.isAdmin = true;
    render(<Theme><EngineBody result={engineResult()} row={row} rowKey="k" /></Theme>);
    expect(screen.getByTestId('engine-setup-admin')).toBeTruthy();
    expect(screen.queryByTestId('engine-setup-member')).toBeNull();
  });

  it('ES-CHAT-3: set up, the picker says nothing about setup', () => {
    render(<Theme><EngineBody result={engineResult({ setupPending: false })} row={row} rowKey="k" /></Theme>);
    expect(screen.queryByTestId('engine-setup-member')).toBeNull();
  });

  it('ES-CHAT-4: an admission or a run that fails on setup ends with the same sentence, in every language', async () => {
    const codes = [
      () => admissionRefusalText('HTTP_AGENT_HARNESS_ENGINE_RUNS_OFF'),
      () => admissionRefusalText('HTTP_AGENT_HARNESS_ENGINE_SANDBOX_MISSING'),
      () => admissionRefusalText('HTTP_AGENT_HARNESS_ENGINE_ISOLATION_UNAVAILABLE'),
      () => runErrorText('gvisor_unavailable'),
    ];
    expect(codes.map((text) => text())).toEqual([SENTENCE, SENTENCE, SENTENCE, SENTENCE]);
    try {
      for (const lng of LOCALES) {
        await i18n.changeLanguage(lng);
        const own = i18n.t('aiAccounts.codingEngine.setup.memberNotReady');
        expect(i18n.exists('aiAccounts.codingEngine.setup.memberNotReady', { lng, fallbackLng: false }), lng).toBe(true);
        expect(codes.map((text) => text()), lng).toEqual([own, own, own, own]);
        expect(own, lng).not.toMatch(/install|HARNESS_|gVisor|\.sh/);
      }
    } finally {
      await i18n.changeLanguage('en-US');
    }
  });
});
