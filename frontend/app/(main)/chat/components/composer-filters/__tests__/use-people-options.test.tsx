// @vitest-environment jsdom
import { act, renderHook, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { combineStatus, rankPeople, usePeopleOptions, type PeopleRole } from '../use-people-options';

const searchPeople = vi.fn();
vi.mock('@/chat/api', () => ({ ChatApi: { searchPeople: (...args: unknown[]) => searchPeople(...args) } }));

const AUTHOR = { id: 'p-author', name: 'Ann Author' };
const EDITOR = { id: 'p-editor', name: 'Eddie Editor' };

beforeEach(() => {
  searchPeople.mockReset();
});

describe('usePeopleOptions: rows belong to the field they were asked for', () => {
  it('does not offer the author rows of a query for the editor field while the editor answer is on its way', async () => {
    let answerEditor: (rows: unknown[]) => void = () => undefined;
    searchPeople.mockImplementation((q: { role?: string }) =>
      q.role === 'editor' ? new Promise((resolve) => { answerEditor = resolve; }) : Promise.resolve([AUTHOR]),
    );
    const { result, rerender } = renderHook(
      ({ role }: { role: PeopleRole }) => usePeopleOptions({ agentKey: 'a', query: 'an', role, enabled: true }),
      { initialProps: { role: 'author' as PeopleRole } },
    );
    await waitFor(() => expect(result.current.people).toEqual([AUTHOR]));

    rerender({ role: 'editor' });
    // Same query, other field: the stored author rows are not the editor's answer.
    expect(result.current.people).toEqual([]);
    await waitFor(() => expect(searchPeople).toHaveBeenCalledWith(expect.objectContaining({ role: 'editor' }), expect.anything()));
    await act(async () => answerEditor([EDITOR]));
    await waitFor(() => expect(result.current.people).toEqual([EDITOR]));
  });
});

describe('usePeopleOptions: rows belong to the agent they were asked for', () => {
  it('does not offer the rows of one agent while the next agent answers', async () => {
    let answerNext: (rows: unknown[]) => void = () => undefined;
    searchPeople.mockImplementation((q: { agentKey?: string }) =>
      q.agentKey === 'b' ? new Promise((resolve) => { answerNext = resolve; }) : Promise.resolve([AUTHOR]),
    );
    const { result, rerender } = renderHook(
      ({ agentKey }: { agentKey: string }) => usePeopleOptions({ agentKey, query: '', role: 'author', enabled: true }),
      { initialProps: { agentKey: 'a' } },
    );
    await waitFor(() => expect(result.current.people).toEqual([AUTHOR]));
    rerender({ agentKey: 'b' });
    expect(result.current.people).toEqual([]);
    await waitFor(() => expect(searchPeople).toHaveBeenCalledWith(expect.objectContaining({ agentKey: 'b' }), expect.anything()));
    await act(async () => answerNext([EDITOR]));
    await waitFor(() => expect(result.current.people).toEqual([EDITOR]));
  });
});

describe('the home lookups', () => {
  it('ranks you first, then people with records you can read, then the other members, three hits', () => {
    const rows = [
      { id: 'm', name: 'Member', linked: false },
      { id: 'a', name: 'A' },
      { id: 'me', name: 'Me', isCurrentUser: true },
      { id: 'b', name: 'B' },
      { id: 'c', name: 'C' },
    ];
    const ranked = rankPeople(rows);
    expect(ranked.peopleRows.map((p) => p.id)).toEqual(['me', 'm', 'a', 'b', 'c']);
    expect(ranked.hits.map((p) => p.id)).toEqual(['me', 'a', 'b']);
  });

  it('one status for two lookups: either failure shows, both answers make it ready', () => {
    expect(combineStatus('ready', 'ready')).toBe('ready');
    expect(combineStatus('ready', 'error')).toBe('error');
    expect(combineStatus('ready', 'loading')).toBe('loading');
    expect(combineStatus('short', 'short')).toBe('short');
    expect(combineStatus('idle', 'idle')).toBe('idle');
  });
});
