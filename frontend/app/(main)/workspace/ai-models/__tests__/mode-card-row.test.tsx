/**
 * The Mode row on Settings → AI Models: hidden cards behind the release switch, the effective mode
 * shown honestly (degraded, set by the deployment), unknown states not offered, Custom badge.
 */
import { en } from '@/lib/__tests__/test-i18n';
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { readAiModeStatus } from '../ai-mode-types';
import { parseOverrideSpecs } from '../ai-mode-contract';
import { ALL_SHAPES, SEVERAL_MODELS_WITH_MODE } from './fixtures/ai-models-response';

const aiModeApi = vi.hoisted(() => ({ preview: vi.fn(), apply: vi.fn(), getStatus: vi.fn() }));
vi.mock('../api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../api')>()),
  AiModeApi: aiModeApi,
}));

const swr = vi.hoisted(() => ({ revalidated: [] as string[] }));
vi.mock('@/lib/api/swr-cache', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api/swr-cache')>();
  return {
    ...actual,
    revalidateSwrNamespace: (ns: Parameters<typeof actual.revalidateSwrNamespace>[0]) => {
      swr.revalidated.push(ns);
      actual.revalidateSwrNamespace(ns);
    },
  };
});

import { ModeCardRow } from '../components/ai-mode/mode-card-row';
import { SWR_NS } from '@/lib/api/swr-cache';

const M = en.workspace.aiModels.aiMode;
const SPECS = parseOverrideSpecs({
  overrides: {
    webSearch: { type: 'bool', liveness: 'live', modes: '*' },
    agentChatMode: { type: 'enum', values: ['agent', 'quick'], liveness: 'live', modes: 'private' },
    keepMax: { type: 'int', min: 1, max: 30, liveness: 'live', modes: '*' },
    'indexing.classify': { type: 'bool', liveness: 'live_per_record', modes: '*' },
  },
});

function renderRow(raw: unknown, props: Partial<React.ComponentProps<typeof ModeCardRow>> = {}) {
  const onReload = vi.fn();
  render(
    <Theme>
      <ModeCardRow
        status={readAiModeStatus(raw)}
        loading={false}
        error={null}
        onReload={onReload}
        overrideSpecs={SPECS}
        {...props}
      />
    </Theme>,
  );
  return { onReload };
}

const SWITCH_OFF = {
  stored: null,
  effective: { mode: 'cloud', source: 'default', degraded: false, clampedFrom: null },
  deploymentFloor: null,
  privateModesAvailable: false,
  contractVersion: 1,
  cards: { cloud: { state: 'current' }, cpu: { state: 'hidden' }, gpu_small: { state: 'hidden' }, gpu_large: { state: 'hidden' } },
  custom: false,
};

const SWITCH_ON = {
  stored: { mode: 'cloud', overrides: { webSearch: true, agentChatMode: 'quick' }, contractVersion: 1 },
  effective: { mode: 'cloud', source: 'stored', degraded: false, clampedFrom: null },
  deploymentFloor: null,
  privateModesAvailable: true,
  contractVersion: 1,
  cards: {
    cloud: { state: 'current' },
    cpu: { state: 'available' },
    gpu_small: { state: 'blocked', reasons: ['NO_LOCAL_LLM', 'SOMETHING_NEW'] },
    gpu_large: { state: 'probing' },
  },
  custom: false,
};

beforeEach(() => {
  for (const mock of Object.values(aiModeApi)) mock.mockReset();
  swr.revalidated.length = 0;
  // jsdom has no layout; the drawer's Select measures its trigger.
  globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} } as never;
});
afterEach(cleanup);

describe('ModeCardRow', () => {
  it('with the switch off shows only the read-only Cloud models label', () => {
    renderRow(SWITCH_OFF);
    expect(screen.getByText('Current mode: Cloud models')).toBeTruthy();
    expect(screen.queryByTestId('ai-mode-card-cloud')).toBeNull();
    expect(screen.queryByTestId('ai-mode-card-cpu')).toBeNull();
    expect(screen.queryByRole('button', { name: M.use })).toBeNull();
    expect(screen.queryByRole('button', { name: new RegExp(M.advanced) })).toBeNull();
    expect(screen.getByText(M.propagation)).toBeTruthy();
  });

  it('with the switch off still names a private mode set by the deployment, and a degraded read', () => {
    renderRow({
      ...SWITCH_OFF,
      effective: { mode: 'cpu', source: 'env', degraded: true, clampedFrom: null },
      deploymentFloor: 'cpu',
    });
    expect(screen.getByText('Current mode: Private · CPU')).toBeTruthy();
    expect(screen.getByText(M.sources.env)).toBeTruthy();
    expect(screen.queryByTestId('ai-mode-raw-id')).toBeNull();
    expect(screen.getByText(M.degradedBadge)).toBeTruthy();
    expect(screen.getByText(M.degraded)).toBeTruthy();
    expect(screen.getByText('This deployment requires at least Private · CPU.')).toBeTruthy();
  });

  it('shows a source this build does not know as unavailable with its raw id', () => {
    renderRow({ ...SWITCH_OFF, effective: { mode: 'cloud', source: 'from-elsewhere', degraded: false, clampedFrom: null } });
    const effective = screen.getByTestId('ai-mode-effective');
    expect(within(effective).getByText(M.unavailable)).toBeTruthy();
    expect(within(effective).getByTestId('ai-mode-raw-id').textContent).toBe('from-elsewhere');
  });

  it('says who can lift a deployment-held Private mode, and links to how', () => {
    renderRow({
      ...SWITCH_ON,
      stored: { ...SWITCH_ON.stored, mode: 'cpu' },
      effective: { mode: 'cpu', source: 'env', degraded: false, clampedFrom: null },
      deploymentFloor: 'cpu',
      cards: { ...SWITCH_ON.cards, cloud: { state: 'blocked', reasons: ['BELOW_DEPLOYMENT_FLOOR'] }, cpu: { state: 'current' } },
    });
    const cloud = screen.getByTestId('ai-mode-card-cloud');
    expect(within(cloud).getByText(M.reasons.BELOW_DEPLOYMENT_FLOOR)).toBeTruthy();
    const link = within(cloud).getByRole('link', { name: M.howToChange });
    expect(link.getAttribute('href')).toBe('https://docs.pipeshub.com/ai-models/ai-modes#holding-a-deployment-to-a-private-mode');
    expect(link.getAttribute('target')).toBe('_blank');
    // A reason the admin can fix on this page gets no link.
    expect(within(screen.getByTestId('ai-mode-card-gpu_small')).queryByRole('link')).toBeNull();
  });

  it('shows the cards with their states and reasons, and offers only available ones', () => {
    renderRow(SWITCH_ON);
    const cpu = screen.getByTestId('ai-mode-card-cpu');
    expect(within(cpu).getByText(M.states.available)).toBeTruthy();
    expect(within(cpu).getByText(M.privateGuarantee)).toBeTruthy();
    expect(within(cpu).getByRole('button', { name: M.use })).toBeTruthy();

    const small = screen.getByTestId('ai-mode-card-gpu_small');
    expect(within(small).getByText(M.states.blocked)).toBeTruthy();
    expect(within(small).getByText(M.reasons.NO_LOCAL_LLM)).toBeTruthy();
    // A reason this build has no words for: the generic word, and the raw id in small text.
    expect(within(small).getByText(M.unavailable)).toBeTruthy();
    expect(within(small).getAllByTestId('ai-mode-raw-id').map((node) => node.textContent)).toEqual(['SOMETHING_NEW']);
    expect(within(small).queryByRole('button', { name: M.use })).toBeNull();

    const large = screen.getByTestId('ai-mode-card-gpu_large');
    expect(within(large).getByText(M.unavailable)).toBeTruthy();
    expect(within(large).getByTestId('ai-mode-raw-id').textContent).toBe('probing');
    expect(within(large).queryByRole('button', { name: M.use })).toBeNull();

    expect(within(screen.getByTestId('ai-mode-card-cloud')).queryByRole('button', { name: M.use })).toBeNull();
  });

  it('opens the diff for the chosen card with the overrides that apply to it', async () => {
    aiModeApi.preview.mockReturnValue(new Promise(() => undefined));
    renderRow({ ...SWITCH_ON, stored: { ...SWITCH_ON.stored, mode: 'gpu_small' } , cards: { ...SWITCH_ON.cards, cloud: { state: 'available' } } });

    fireEvent.click(within(screen.getByTestId('ai-mode-card-cloud')).getByRole('button', { name: M.use }));
    await waitFor(() => expect(aiModeApi.preview).toHaveBeenCalledTimes(1));
    // agentChatMode applies to private modes only, so it is not sent with cloud.
    expect(aiModeApi.preview.mock.calls[0][0]).toEqual({ mode: 'cloud', overrides: { webSearch: true }, contractVersion: 1 });
    expect(await screen.findByText('Switch to Cloud models')).toBeTruthy();
  });

  it('hides the Advanced entry point when the drawer would show no setting', () => {
    const allPlanned = parseOverrideSpecs({
      overrides: {
        webSearch: { type: 'bool', liveness: 'live', modes: '*', consumer: 'planned' },
        keepMax: { type: 'int', min: 1, max: 30, liveness: 'live', modes: '*', consumer: 'planned' },
      },
    });
    renderRow(SWITCH_ON, { overrideSpecs: allPlanned });
    expect(screen.getByTestId('ai-mode-card-cpu')).toBeTruthy();
    expect(screen.queryByRole('button', { name: new RegExp(M.advanced) })).toBeNull();
    cleanup();

    // A setting offered only for private modes does not count while the stored mode is cloud.
    const privateOnly = parseOverrideSpecs({
      overrides: { agentChatMode: { type: 'enum', values: ['agent', 'quick'], liveness: 'live', modes: 'private' } },
    });
    renderRow(SWITCH_ON, { overrideSpecs: privateOnly });
    expect(screen.queryByRole('button', { name: new RegExp(M.advanced) })).toBeNull();
    cleanup();

    renderRow(SWITCH_ON, { overrideSpecs: SPECS });
    expect(screen.getByRole('button', { name: new RegExp(M.advanced) })).toBeTruthy();
  });

  it('shows the Custom badge when the stored settings differ from the preset', () => {
    renderRow({ ...SWITCH_ON, custom: true });
    expect(within(screen.getByTestId('ai-mode-effective')).getByText(M.custom)).toBeTruthy();
  });

  it('lists the contract settings with liveness chips; an edit marks Custom and opens the diff', async () => {
    aiModeApi.preview.mockReturnValue(new Promise(() => undefined));
    renderRow({
      ...SWITCH_ON,
      stored: { mode: 'cpu', overrides: {}, contractVersion: 1 },
      effective: { mode: 'cpu', source: 'stored', degraded: false, clampedFrom: null },
      cards: { ...SWITCH_ON.cards, cloud: { state: 'available' }, cpu: { state: 'current' } },
    });

    fireEvent.click(screen.getByRole('button', { name: new RegExp(M.advanced) }));
    const classify = await screen.findByTestId('ai-mode-override-indexing.classify');
    expect(within(classify).getByText(M.liveness.live_per_record)).toBeTruthy();
    expect(within(screen.getByTestId('ai-mode-override-webSearch')).getByText(M.liveness.live)).toBeTruthy();
    expect(screen.getByTestId('ai-mode-override-agentChatMode')).toBeTruthy();
    expect(screen.queryAllByText(M.custom)).toHaveLength(0);

    fireEvent.change(screen.getByRole('textbox', { name: M.settings.keepMax }), { target: { value: '10' } });
    expect(screen.getAllByText(M.custom).length).toBeGreaterThan(0);
    fireEvent.click(screen.getByRole('button', { name: M.drawer.review }));

    await waitFor(() => expect(aiModeApi.preview).toHaveBeenCalledTimes(1));
    expect(aiModeApi.preview.mock.calls[0][0]).toEqual({ mode: 'cpu', overrides: { keepMax: 10 }, contractVersion: 1 });
  });

  it('offers no card and a retry when the mode could not be read', () => {
    const onReload = vi.fn();
    render(
      <Theme>
        <ModeCardRow status={null} loading={false} error={new Error('down')} onReload={onReload} overrideSpecs={SPECS} />
      </Theme>,
    );
    expect(screen.queryByTestId('ai-mode-section')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: M.retry }));
    expect(onReload).toHaveBeenCalled();
  });
});

describe('ModeCardRow with the models the page really loads', () => {
  // The page passes the `models` object of GET /ai-models: lists plus `modelRoles` and `aiMode`.
  it.each(Object.entries(ALL_SHAPES))('renders with the %s response, switch on and off', (_name, body) => {
    renderRow(SWITCH_ON, { configuredModels: body.models as never });
    expect(screen.getByTestId('ai-mode-section')).toBeTruthy();
    expect(screen.getByTestId('ai-mode-card-cpu')).toBeTruthy();
    cleanup();
    renderRow(SWITCH_OFF, { configuredModels: body.models as never });
    expect(screen.getByText('Current mode: Cloud models')).toBeTruthy();
  });

  it('a save confirmed after a lost stream refreshes every view of the model settings, roles included', async () => {
    const moves = {
      diffHash: 'h1',
      docDigest: 'd1',
      diff: { roles: [{ role: 'indexing', from: 'k-cloud', to: 'k-local' }], defaults: [], blocked: [], policy: [], unresolved: [] },
    };
    aiModeApi.preview
      .mockResolvedValueOnce(moves)
      .mockResolvedValue({ diffHash: 'h2', docDigest: 'd2', diff: { roles: [], defaults: [], blocked: [], policy: [], unresolved: [] } });
    aiModeApi.apply.mockResolvedValue({ kind: 'interrupted', cause: 'dropped', message: null });
    aiModeApi.getStatus.mockResolvedValue({ ...readAiModeStatus(SWITCH_ON), stored: { mode: 'cpu', overrides: { webSearch: true, agentChatMode: 'quick' }, contractVersion: 1 }, docDigest: 'd2' });
    renderRow(SWITCH_ON);

    fireEvent.click(within(screen.getByTestId('ai-mode-card-cpu')).getByRole('button', { name: M.use }));
    fireEvent.click(await screen.findByRole('button', { name: M.dialog.confirm }));
    await screen.findByText(/Private · CPU is now the AI mode\./);
    // The stream's end refreshed before the save landed; the confirmation refreshes again, the roles with it.
    expect(swr.revalidated).toContain(SWR_NS.aiModelConfig);
  });

  it('names the models in the diff from that response', async () => {
    aiModeApi.preview.mockResolvedValue({
      diffHash: 'h1',
      docDigest: 'd1',
      diff: {
        roles: [{ role: 'indexing', from: 'k-cloud', to: 'k-local' }],
        defaults: [],
        blocked: [],
        policy: [],
        unresolved: [],
      },
    });
    renderRow(SWITCH_ON, { configuredModels: SEVERAL_MODELS_WITH_MODE.models as never });
    fireEvent.click(within(screen.getByTestId('ai-mode-card-cpu')).getByRole('button', { name: M.use }));
    expect(await screen.findByText('indexing: gpt-4o-mini → Local Qwen')).toBeTruthy();
  });
});

describe('ModeCardRow advisory reasons', () => {
  // The server never runs a health check to answer GET; the job checks the model when the mode is applied.
  const AFTER_CPU_SWITCH = {
    ...SWITCH_ON,
    stored: { mode: 'cpu', overrides: {}, contractVersion: 1 },
    effective: { mode: 'cpu', source: 'stored', degraded: false, clampedFrom: null },
    cards: {
      cloud: { state: 'available', reasons: [] },
      cpu: { state: 'current', reasons: [] },
      gpu_small: { state: 'available', reasons: ['LLM_HEALTH_UNKNOWN'] },
      gpu_large: { state: 'blocked', reasons: ['NO_LOCAL_LLM'] },
    },
  };

  it('on a card that can be chosen, says when the check happens and does not read as a warning', () => {
    renderRow(AFTER_CPU_SWITCH);
    const small = screen.getByTestId('ai-mode-card-gpu_small');
    const advisory = within(small).getByText('The local LLM is health-checked when you apply this mode.');
    expect(advisory.getAttribute('data-accent-color')).toBe('gray');
    expect(within(small).queryByText(/has passed its health check/)).toBeNull();
    expect(within(small).getByRole('button', { name: M.use })).toBeTruthy();
  });

  it('keeps a blocking reason in the warning colour', () => {
    renderRow(AFTER_CPU_SWITCH);
    const large = screen.getByTestId('ai-mode-card-gpu_large');
    expect(within(large).getByText(M.reasons.NO_LOCAL_LLM).getAttribute('data-accent-color')).toBe('amber');
  });
});
