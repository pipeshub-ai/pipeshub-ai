/**
 * E8: the AI accounts, schedules, memories and harness-policy calls are quiet
 * (no toast), so the page is the only place a failure is read. Every kind of
 * failure keeps the server's own reason and the reference it logged it under;
 * the client's stand-ins and technical text never reach the page.
 */
import React from 'react';
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { apiClient } from '@/lib/api';
import { processError } from '@/lib/api/api-error';
import { i18n } from '@/lib/i18n';
import { toAccountsError } from '../api';
import { failureText } from '../failure-text';
import { LoadState } from '../components/load-state';
import { refusalText, toHarnessError } from '../../harness-ui/refusal';
import { toCpError } from '../../harness-ui/control-plane-api';
import { SCHEDULE_REFUSALS } from '../../schedules/copy';
import { MEMORY_REFUSALS } from '../../memories/api';
import { RememberSwitch } from '../../memories/components/remember-switch';
import { useMemoriesStore } from '../../memories/store';

vi.mock('@/lib/api', () => ({
  apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

const put = vi.mocked(apiClient.put);

/** What `apiClient` rejects with: `processError` over the AxiosError of a real answer. */
function answered(status: number, data: unknown) {
  const config = { headers: new AxiosHeaders(), url: '/api/v1/agent-harness/x' };
  const response = { status, statusText: '', data, headers: {}, config } as AxiosResponse;
  return processError(new AxiosError(`Request failed with status code ${status}`, 'ERR_BAD_REQUEST', config, {}, response));
}

/** Node's error envelope. */
const node = (status: number, code: string, message: string, requestId = 'req-7f3a') =>
  answered(status, { error: { code, message, requestId } });

const t = ((key: string, options?: Record<string, unknown>) =>
  options?.id ? `<${key}:${String(options.id)}>` : `<${key}>`) as unknown as Parameters<typeof refusalText>[0];

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('toAccountsError keeps the reason for every kind', () => {
  it.each([
    ['403 on a read', 403, false, 'forbidden'],
    ['404', 404, true, 'not_found'],
    ['409 on a write', 409, true, 'conflict'],
    ['500', 500, false, 'failed'],
    ['503', 503, false, 'unavailable'],
  ])('E8-1: %s keeps the message and the reference', (_name, status, write, kind) => {
    const error = toAccountsError(node(status, 'HTTP_X', 'Model settings are managed by your IT team.'), write);
    expect(error).toEqual({ kind, status, message: 'Model settings are managed by your IT team.', requestId: 'req-7f3a' });
  });

  it('E8-2: the client\'s stand-in for an empty body, technical text and "Admin access required" are not reasons', () => {
    expect(toAccountsError(answered(403, {}))).toEqual({ kind: 'forbidden', status: 403, message: null });
    expect(toAccountsError(answered(503, ''))).toMatchObject({ kind: 'unavailable', message: null });
    expect(toAccountsError(answered(500, { message: 'Traceback (most recent call last): KeyError' }))).toMatchObject({
      kind: 'failed',
      message: null,
    });
    expect(toAccountsError(node(400, 'HTTP_BAD_REQUEST', 'Admin access required'))).toMatchObject({
      kind: 'forbidden',
      message: null,
      requestId: 'req-7f3a',
    });
    expect(toAccountsError(new Error('not loaded'))).toEqual({ kind: 'unavailable', status: null, message: null });
  });

  it('E8-3: a control-plane refusal keeps its reason on a read too', () => {
    const error = toCpError(answered(403, { problem: { code: 'CP_FORBIDDEN', message: 'Only security admins edit this policy.' } }));
    expect(error).toMatchObject({ kind: 'forbidden', message: 'Only security admins edit this policy.', code: 'CP_FORBIDDEN' });
  });
});

describe('the pages read the reason', () => {
  it('E8-4: a schedule save refused without a known code reads the server, then the reference', () => {
    const error = toHarnessError(node(403, 'HTTP_FORBIDDEN', 'Only the owner of this schedule can change it.'), true);
    expect(refusalText(t, SCHEDULE_REFUSALS, error)).toBe(
      'Only the owner of this schedule can change it. <aiAccounts.common.reference:req-7f3a>',
    );
  });

  it('E8-5: a known code keeps its translated copy; no reason keeps the generic copy and the reference', () => {
    const known = toHarnessError(node(404, 'HTTP_AGENT_HARNESS_MEMORY_NOT_FOUND', 'Memory m1 not found'), true);
    expect(refusalText(t, MEMORY_REFUSALS, known)).toBe('<memories.refusal.notFound>');
    expect(refusalText(t, MEMORY_REFUSALS, toHarnessError(answered(403, { error: { code: 'HTTP_FORBIDDEN', message: '', requestId: 'req-1' } })))).toBe(
      '<aiAccounts.common.forbidden> <aiAccounts.common.reference:req-1>',
    );
  });

  it('E8-6: failureText reads the reason of any failed call, else the fallback', () => {
    expect(failureText(t, toAccountsError(node(403, 'HTTP_FORBIDDEN', 'Engine choice is locked by your organization.')), 'x')).toBe(
      'Engine choice is locked by your organization. <aiAccounts.common.reference:req-7f3a>',
    );
    expect(failureText(t, node(500, 'HTTP_INTERNAL', 'Something went wrong while PipesHub tried to save it.'), 'x')).toBe(
      'Something went wrong while PipesHub tried to save it. <aiAccounts.common.reference:req-7f3a>',
    );
    expect(failureText(t, new Error('boom'), 'fallback')).toBe('fallback');
  });

  it('E8-7: a failed section load shows the server reason and its reference', () => {
    const error = toAccountsError(node(403, 'HTTP_FORBIDDEN', 'AI accounts are managed by your IT team.'));
    render(
      <Theme>
        <LoadState load={{ status: 'error', error }} onRetry={() => undefined}>
          {() => null}
        </LoadState>
      </Theme>,
    );
    const alert = screen.getByRole('alert');
    expect(alert.textContent).toContain('AI accounts are managed by your IT team.');
    expect(alert.textContent).not.toContain('Only organization admins can manage this.');
    expect(screen.getByTestId('load-error-reference').textContent).toBe('Reference: req-7f3a');
  });

  it('E8-8: a refused memory switch shows why', async () => {
    useMemoriesStore.setState({ remember: { status: 'ready', data: true } });
    put.mockRejectedValueOnce(node(403, 'HTTP_FORBIDDEN', 'Memory is turned off for your organization.'));
    render(
      <Theme>
        <RememberSwitch />
      </Theme>,
    );
    fireEvent.click(screen.getByRole('switch', { name: 'Remember things about me' }));
    await waitFor(() =>
      expect(screen.getByRole('alert').textContent).toBe('Memory is turned off for your organization. Reference: req-7f3a'),
    );
  });
});
