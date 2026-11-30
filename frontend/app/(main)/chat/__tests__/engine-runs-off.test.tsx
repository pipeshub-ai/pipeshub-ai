/**
 * Coding engines turned off on the server (`ENGINE_RUNS_OFF`: no live worker runs engines): a person is told their
 * admin can finish setup (ENGINE-SETUP's one sentence, no causes), an admin of a server without the setup checks is
 * told the switch to set. A Claude Code that is not installed names, to an admin, the version it must be built at.
 */
import React from 'react';
import { afterEach, beforeAll, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { i18n } from '@/lib/i18n';
import { admissionRefusalText } from '../harness-errors';
import { toCodingEngineView } from '@/app/(main)/workspace/ai-accounts/api';
import { CodingEngineSelect } from '@/app/(main)/workspace/ai-accounts/components/coding-engine-select';
import type { CodingEngineOption } from '@/app/(main)/workspace/ai-accounts/types';

const LOCALES = ['en-US', 'en-IN', 'de-DE', 'es-ES', 'hi-IN', 'ko-KR', 'zh-CN', 'zh-SG', 'zh-TW', 'cs-CZ'];
const ADMIN_FIX =
  'Coding engines are turned off on this server. On Docker Compose, run ./install.sh --enable-engines. Otherwise, set HARNESS_ENGINE_RUNS=true in .env and restart the app.';
const ASK_ADMIN = "Coding engines aren't set up yet. Your admin can finish setup in AI settings.";

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});
afterEach(() => cleanup());

const select = (engines: CodingEngineOption[], audience?: 'admin' | 'member') =>
  render(
    <Theme>
      <CodingEngineSelect
        label="Coding engine"
        helper="Where code tasks run"
        value="none"
        leading={[{ value: 'none', label: 'None' }]}
        engines={engines}
        onChange={() => {}}
        {...(audience !== undefined ? { audience } : {})}
      />
    </Theme>,
  );

describe('coding engines turned off on the server', () => {
  it('an admission refused with ENGINE_RUNS_OFF says setup is not finished, as a missing sandbox does', () => {
    const text = admissionRefusalText('HTTP_AGENT_HARNESS_ENGINE_RUNS_OFF');
    expect(text).toBe(ASK_ADMIN);
    expect(text).toBe(admissionRefusalText('HTTP_AGENT_HARNESS_ENGINE_SANDBOX_MISSING'));
  });

  it('the admin picker names the switch; a member picker says to ask the admin', () => {
    const engines = [{ kind: 'codex', available: false, reason: 'engine_runs_off' }];
    select(engines, 'admin');
    const option = screen.getByRole('option', { name: /Codex/ }) as HTMLOptionElement;
    expect(option.disabled).toBe(true);
    expect(option.textContent).toContain('Coding engines are turned off on this server');
    expect(screen.getByTestId('engine-runs-off').textContent).toBe(ADMIN_FIX);
    cleanup();
    select(engines);
    expect(screen.getByTestId('engine-runs-off').textContent).toBe(ASK_ADMIN);
  });

  it('a missing sandbox add-on says nothing about the switch', () => {
    select([{ kind: 'codex', available: false, reason: 'engine_sandbox_missing' }], 'admin');
    expect(screen.queryByTestId('engine-runs-off')).toBeNull();
  });

  it('every gated language has the texts', () => {
    for (const lng of LOCALES) {
      for (const key of [
        'aiAccounts.codingEngine.setup.memberNotReady',
        'aiAccounts.reasons.engine_runs_off',
        'aiAccounts.codingEngine.reasons.engine_runs_off',
        'aiAccounts.codingEngine.runsOffAdmin',
        'aiAccounts.codingEngine.notInstalledClaudeCode',
      ]) {
        expect(i18n.exists(key, { lng, fallbackLng: false }), `${lng}: ${key}`).toBe(true);
      }
    }
  });
});

describe('a Claude Code that is not installed', () => {
  it("names the version the server's view gives and the script that builds it from the admin's own binary", () => {
    const view = toCodingEngineView({
      engines: [{ kind: 'claude_code', available: false, reason: { code: 'ENGINE_UNAVAILABLE' }, version: '9.8.7' }],
      orgDefault: null,
      choice: 'none',
    });
    expect(view.engines[0]).toEqual({ kind: 'claude_code', available: false, reason: 'engine_unavailable', version: '9.8.7' });
    select(view.engines, 'admin');
    const note = screen.getByTestId('engine-not-installed-claude_code').textContent ?? '';
    expect(note).toContain('needs Claude Code 9.8.7');
    expect(note).toContain('built from your own claude binary');
    expect(note).toContain('deployment/sandbox-images/claude-code/build.sh');
  });

  it('a member reads no install command', () => {
    select([{ kind: 'claude_code', available: false, reason: 'engine_unavailable', version: '9.8.7' }]);
    expect(screen.queryByTestId('engine-not-installed-claude_code')).toBeNull();
  });

  it('without a version (an older server) keeps the generic words', () => {
    select([{ kind: 'claude_code', available: false, reason: 'engine_unavailable' }], 'admin');
    const note = screen.getByTestId('engine-not-installed-claude_code').textContent ?? '';
    expect(note).toContain('deployment/sandbox-images/engine-build.sh claude_code');
  });
});
