import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import { refused, renderWithCache } from './fixtures';

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }));
vi.mock('@/lib/api', () => ({ apiClient: http }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { ReopenSection } from '../reopen-section';

const needs = (reopenNeeded?: unknown, reopenReason: unknown = 'restore') =>
  http.get.mockResolvedValue({ data: { itemsPerSource: null, reopenNeeded, reopenReason } });

beforeEach(() => {
  http.get.mockReset();
  needs(true);
  http.post.mockReset();
});

describe('ReopenSection', () => {
  it.each([
    ['says no', () => needs(false)],
    ['has no such field', () => needs(undefined)],
    ['gives something else', () => needs('true')],
    ['fails', () => http.get.mockRejectedValue(refused(503))],
  ])('is not shown when the server %s', async (_name, answer) => {
    answer();
    const { container } = renderWithCache(<ReopenSection sourceId="src-1" />);
    await waitFor(() => expect(http.get).toHaveBeenCalledWith('/api/v1/connectors/src-1/ingest-admin/settings', expect.anything()));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(container.textContent).toBe('');
  });

  const WHAT_TO_DO =
    'This source stays closed to readers until your program has sent everything again. Then ask the person who runs your PipesHub server to reopen it.';

  it('says after a restore that the source is closed and who reopens it, and offers no button', async () => {
    renderWithCache(<ReopenSection sourceId="src-1" />);
    expect(await screen.findByText('After a restore')).toBeTruthy();
    expect(screen.getByText(`PipesHub was restored from a backup. ${WHAT_TO_DO}`)).toBeTruthy();
    expect(screen.queryByRole('button')).toBeNull();
    expect(http.post).not.toHaveBeenCalled();
  });

  it.each([['another reason', 'retention'], ['no reason', null]])('uses general words for %s', async (_name, reason) => {
    needs(true, reason);
    const { container } = renderWithCache(<ReopenSection sourceId="src-1" />);
    expect(await screen.findByText('Source closed')).toBeTruthy();
    expect(screen.getByText(WHAT_TO_DO)).toBeTruthy();
    expect(container.textContent).not.toContain('restore');
    expect(screen.queryByRole('button')).toBeNull();
  });
});
