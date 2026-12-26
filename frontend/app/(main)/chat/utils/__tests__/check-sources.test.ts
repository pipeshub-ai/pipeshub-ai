/** Whether the sources of a restored selection can still be opened, asked anew, and what a question then goes with. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import '@/lib/__tests__/test-i18n';
import { ErrorType } from '@/lib/api/api-error';

const signedIn = vi.hoisted(() => ({ orgId: 'org-1', userId: 'user-1' }));
vi.mock('@/lib/utils/jwt', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  getOrgIdFromToken: () => signedIn.orgId,
  getUserIdFromToken: () => signedIn.userId,
}));
const hub = vi.hoisted(() => ({ getNodeChildren: vi.fn() }));
vi.mock('@/app/(main)/knowledge-base/api', () => ({ KnowledgeHubApi: hub }));

import { useChatStore } from '@/chat/store';
import { useToastStore } from '@/lib/store/toast-store';
import type { AppliedFilterNode, AppliedFilters } from '@/chat/types';
import { clearSessionCache } from '@/lib/api/session-cache';
import { askedAgainHere, checkSources, sourceChecksDone } from '../check-sources';
import { filtersToRestore, noteDeletedSources, restoreAppliedFilters } from '../restore-applied-filters';
import { isPlainChat, nothingOpenIn, openTurnScope, picksAreClosed, withoutClosedSources } from '../open-scope';

const refusal = (statusCode: number) => ({ type: ErrorType.NOT_FOUND, message: 'no', statusCode });
const meta = () => useChatStore.getState().collectionMetaCache;
const node = (id: string): AppliedFilterNode => ({ id, name: id, nodeType: 'app', connector: 'KB' });
const closed = { name: '', nodeType: 'app', connector: 'KB', unavailable: true };
const pick = (apps: string[]) => useChatStore.getState().setFilters({ apps, kb: [] });

beforeEach(() => {
  hub.getNodeChildren.mockReset().mockResolvedValue({ breadcrumbs: [] });
  useChatStore.getState().reset();
  useChatStore.setState({ collectionMetaCache: {}, collectionNamesCache: {} });
  useToastStore.setState({ toasts: [] });
  Object.assign(signedIn, { orgId: 'org-1', userId: 'user-1' });
});
afterEach(() => vi.useRealTimers());

describe('checkSources', () => {
  it('asks each source under its own type, top-level ones too, and marks a refused one without its name', async () => {
    useChatStore.setState({ collectionMetaCache: { lost: { name: 'Payroll', nodeType: 'app', connector: 'KB' } } });
    hub.getNodeChildren.mockImplementation(async (_type: string, id: string) => {
      if (id === 'lost') throw refusal(404);
      return { breadcrumbs: [] };
    });
    await checkSources({ apps: ['lost', 'open'], recordGroups: ['g1'], records: ['r1'] });

    expect(hub.getNodeChildren.mock.calls.map(([type, id]) => [type, id])).toEqual([
      ['app', 'lost'], ['app', 'open'], ['recordGroup', 'g1'], ['record', 'r1'],
    ]);
    expect(meta().lost).toMatchObject({ unavailable: true, name: '' });
    expect(meta().open?.unavailable).toBeUndefined();
  });

  it.each([401, 408, 429, 500])('leaves what was known when the check itself failed (%i)', async (statusCode) => {
    hub.getNodeChildren.mockRejectedValue(refusal(statusCode));
    await checkSources({ apps: ['a1'] });
    expect(meta().a1?.unavailable).toBeUndefined();
  });

  it('lifts the mark of a source that opens again, and takes the nodes of a stored question', async () => {
    hub.getNodeChildren.mockRejectedValueOnce(refusal(404));
    await checkSources({ apps: ['back'] });
    expect(meta().back?.unavailable).toBe(true);
    await checkSources({ apps: [node('back')] });
    expect(meta().back?.unavailable).toBe(false);
    // No place in the answer: the lookup of places is left to ask for it.
    expect(meta().back?.ancestorIds).toBeUndefined();
  });

  it('says a source is open that was never refused here, so an older mark on a question no longer closes it', async () => {
    hub.getNodeChildren.mockResolvedValue({ breadcrumbs: [{ id: 'gone', name: 'Handbook', nodeType: 'app' }] });
    const turn = { apps: [{ ...node('gone'), deleted: true }], kb: [] };
    expect(nothingOpenIn(turn, meta())).toBe(true);
    await checkSources(turn);
    expect(meta().gone).toMatchObject({ unavailable: false, name: 'Handbook' });
    expect(nothingOpenIn(turn, meta())).toBe(false);
    // Asked again, the question carries no mark on.
    expect(openTurnScope(turn as never)?.apps).toEqual([node('gone')]);

    hub.getNodeChildren.mockRejectedValue(refusal(404));
    await checkSources(turn);
    expect(nothingOpenIn(turn, meta())).toBe(true);
  });

  it('a chat read since that marks a source as deleted closes it again, also in an older question, until a new check', async () => {
    await checkSources({ apps: [node('gone')] });
    useChatStore.setState({ collectionMetaCache: { gone: { ...node('gone'), unavailable: false }, open: { ...node('open'), unavailable: false } } });
    const older = { apps: [{ ...node('gone'), deleted: true }], kb: [] };
    noteDeletedSources([older, null, { apps: [node('open')], kb: [] }]);
    expect(meta().gone).toMatchObject({ name: '', unavailable: true });
    expect(meta().open?.unavailable).toBe(false);
    expect(openTurnScope(older)).toBeNull();

    hub.getNodeChildren.mockResolvedValue({ breadcrumbs: [{ id: 'gone', name: 'Handbook', nodeType: 'app' }] });
    await checkSources(older);
    expect(openTurnScope(older)?.apps).toEqual([node('gone')]);
  });

  it.each([
    ['found open before', { ...node('gone'), unavailable: false }],
    ['not known yet', undefined],
    ['not checked yet', { ...node('gone') }],
    ['refused before', { ...closed, refusedAt: 500 }],
  ])('a check made before the chat was read does not lift its mark when it answers after it (%s)', async (_, known) => {
    let answer: (value: unknown) => void = () => undefined;
    hub.getNodeChildren.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    useChatStore.setState({ collectionMetaCache: known ? { gone: known } : {} });
    vi.useFakeTimers({ toFake: ['Date'], now: 1_000 });
    const earlier = checkSources({ apps: ['gone'] });
    vi.setSystemTime(2_000);
    noteDeletedSources([{ apps: [{ ...node('gone'), deleted: true }], kb: [] }]);
    answer({ breadcrumbs: [{ id: 'gone', name: 'Handbook', nodeType: 'app' }] });
    await earlier;
    expect(meta().gone?.unavailable).toBe(true);
  });

  it('gives a source that opens again its name and place back, and keeps those it has', async () => {
    const refused = { ...closed, nodeType: 'record', ancestorIds: [] };
    useChatStore.setState({ collectionMetaCache: { back: refused, placed: { ...refused, name: 'Known', ancestorIds: ['kb-2'] } } });
    hub.getNodeChildren.mockImplementation(async (_type: string, id: string) => ({
      breadcrumbs: [{ id: 'kb-1', name: 'Specs', nodeType: 'app' }, { id, name: 'Plan', nodeType: 'record' }],
    }));
    await checkSources({ records: ['back', 'placed'] });
    expect(meta().back).toMatchObject({ unavailable: false, name: 'Plan', ancestorIds: ['kb-1'] });
    expect(meta().placed).toMatchObject({ unavailable: false, name: 'Known', ancestorIds: ['kb-2'] });
  });

  it('waits for no check of a session that ended, whose answer never comes', () => {
    hub.getNodeChildren.mockReturnValue(new Promise(() => {}));
    void checkSources({ apps: ['a1'] });
    expect(sourceChecksDone()).not.toBeNull();
    clearSessionCache();
    expect(sourceChecksDone()).toBeNull();
  });

  it.each([{ userId: 'user-2' }, { orgId: 'org-2' }])('marks and lifts nothing once someone else is signed in (%o)', async (next) => {
    useChatStore.setState({ collectionMetaCache: { was: closed } });
    hub.getNodeChildren.mockImplementation(async (_type: string, id: string) => {
      Object.assign(signedIn, next);
      if (id === 'lost') throw refusal(404);
      return {};
    });
    await checkSources({ apps: ['lost'] });
    Object.assign(signedIn, { orgId: 'org-1', userId: 'user-1' });
    await checkSources({ apps: ['was'] });
    expect(meta().lost).toBeUndefined();
    expect(meta().was?.unavailable).toBe(true);
  });

  it('has nothing to wait for without sources or once done, and never waits past its limit', async () => {
    expect(checkSources({ apps: [], kb: [] })).toBeNull();
    expect(sourceChecksDone()).toBeNull();

    vi.useFakeTimers();
    let answer!: (value: unknown) => void;
    hub.getNodeChildren.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    void checkSources({ apps: ['slow'] });
    const done = vi.fn();
    void sourceChecksDone()?.then(done);
    await vi.advanceTimersByTimeAsync(4000);
    expect(done).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1500);
    expect(done).toHaveBeenCalled();
    answer({});
    await vi.advanceTimersByTimeAsync(0);
    expect(sourceChecksDone()).toBeNull();
  });

  it('holds no question for a check of a session that has ended', () => {
    hub.getNodeChildren.mockReturnValue(new Promise(() => {}));
    void checkSources({ apps: ['slow'] });
    expect(sourceChecksDone()).not.toBeNull();
    clearSessionCache();
    expect(sourceChecksDone()).toBeNull();
  });
});

describe('askedAgainHere', () => {
  it('is true once the sources were asked about, unless an answer started or another chat was opened', async () => {
    useChatStore.setState({ collectionMetaCache: { back: closed } });
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.getState().setActiveSlot(slotId);
    expect(await askedAgainHere({ apps: ['back'] }, slotId)).toBe(true);
    expect(meta().back?.unavailable).toBe(false);

    hub.getNodeChildren.mockImplementationOnce(async () => useChatStore.getState().updateSlot(slotId, { isStreaming: true }));
    expect(await askedAgainHere({ apps: ['back'] }, slotId)).toBe(false);
    useChatStore.getState().updateSlot(slotId, { isStreaming: false });
    hub.getNodeChildren.mockImplementationOnce(async () => useChatStore.getState().clearActiveSlot());
    expect(await askedAgainHere({ apps: ['back'] }, slotId)).toBe(false);
    expect(useToastStore.getState().toasts).toHaveLength(2);
  });
});

describe('the scope a plain chat asks in', () => {
  it('leaves closed sources out, and tells a selection with none left from one with nothing picked', () => {
    const cache = { lost: closed };
    expect(withoutClosedSources({ apps: ['lost', 'open'], kb: [] }, cache)).toEqual({ apps: ['open'], kb: [] });
    expect(nothingOpenIn({ apps: ['lost'], kb: [] }, cache)).toBe(true);
    expect(nothingOpenIn({ apps: ['lost', 'open'], kb: [] }, cache)).toBe(false);
    expect(nothingOpenIn({ apps: [], kb: [] }, cache)).toBe(false);
  });

  it("is no agent's chat and no project's", () => {
    const slotId = useChatStore.getState().createSlot(null);
    const plain = () => isPlainChat(useChatStore.getState(), slotId);
    expect(plain()).toBe(true);
    expect(isPlainChat(useChatStore.getState(), slotId, 'agent-1')).toBe(false);
    useChatStore.getState().updateSlot(slotId, { projectId: 'p1' });
    expect(plain()).toBe(false);
  });

  it('is a chat moved out of its project at once, though the address still names it', () => {
    const slotId = useChatStore.getState().createSlot('conv-1');
    useChatStore.setState({ activeProjectId: 'p1' });
    useChatStore.getState().moveConversationToProject('conv-1', 'p1');
    expect(isPlainChat(useChatStore.getState(), slotId)).toBe(false);
    useChatStore.getState().moveConversationToProject('conv-1', null);
    expect(isPlainChat(useChatStore.getState(), slotId)).toBe(true);
    useChatStore.setState({ activeProjectId: null });
  });

  it('a closed source holds up nothing that looks in no source: web search, and agent mode with internal search off', () => {
    useChatStore.setState({ collectionMetaCache: { lost: closed } });
    pick(['lost']);
    const held = (
      queryMode: 'agent' | 'chat' | 'web-search',
      internalSearch: boolean,
      mode: 'chat' | 'search' = 'chat'
    ) => {
      const { settings } = useChatStore.getState();
      useChatStore.setState({
        settings: { ...settings, mode, queryMode, agentCapabilities: { ...settings.agentCapabilities, internalSearch } },
      });
      const blocked = picksAreClosed(useChatStore.getState());
      if (mode === 'chat') expect(openTurnScope({ apps: [node('lost')], kb: [] })).toEqual(blocked ? null : { apps: [], kb: [], narrowed: true });
      return blocked;
    };
    expect(held('agent', true)).toBe(true);
    expect(held('agent', false)).toBe(false);
    expect(held('web-search', true)).toBe(false);
    // The switch is not sent in this mode, and the search view searches whatever it says.
    expect(held('chat', false)).toBe(true);
    expect(held('agent', false, 'search')).toBe(true);
  });

  it('says of a stored question asked again with none of its picks left that the chat was limited', () => {
    useChatStore.setState({ collectionMetaCache: { lost: closed } });
    const named = { ...node('named'), mentioned: true };
    const again = (turn: AppliedFilters, noSource = true) => openTurnScope(turn, noSource);
    const reopened = (applied: AppliedFilters | null) => filtersToRestore([applied], false);

    // One that looks in no source, and one that names another source with @.
    for (const [apps, left, noSource] of [[[node('lost')], [], true], [[node('lost'), named], [named], false]] as const) {
      const next = again({ apps: [...apps], kb: [] }, noSource);
      expect(next).toEqual({ apps: [...left], kb: [], narrowed: true });
      restoreAppliedFilters(reopened(next), false);
      expect(picksAreClosed(useChatStore.getState())).toBe(true);
      useChatStore.getState().setFilters({ apps: [], kb: [] });
    }
    // Nothing was picked, or one of the picks is still open.
    expect(again({ apps: [], kb: [] })).toEqual({ apps: [], kb: [] });
    expect(again({ apps: [named], kb: [] })).toEqual({ apps: [named], kb: [] });
    expect(again({ apps: [node('lost'), node('open')], kb: [] })).toEqual({ apps: [node('open')], kb: [] });
  });

  it('asks a stored question again in what is left of it, else in what is picked now, never in everything', () => {
    useChatStore.setState({ collectionMetaCache: { lost: closed, other: { name: 'Other', nodeType: 'app', connector: 'KB' } } });
    expect(openTurnScope({ apps: [node('lost'), node('open')], kb: [] })).toEqual({ apps: [node('open')], kb: [] });

    pick(['lost', 'other']);
    expect(openTurnScope({ apps: [node('lost')], kb: [] })?.apps).toEqual([{ id: 'other', name: 'Other', nodeType: 'app', connector: 'KB' }]);

    // Deleted since, as the stored question says: no lookup has to know it.
    const gone = { ...node('gone'), deleted: true };
    expect(openTurnScope({ apps: [gone, node('open')], kb: [] })?.apps).toEqual([node('open')]);
    expect(openTurnScope({ apps: [gone], kb: [] })?.apps.map(({ id }) => id)).toEqual(['other']);

    for (const apps of [['lost'], []]) {
      useToastStore.setState({ toasts: [] });
      pick(apps);
      expect(openTurnScope({ apps: [node('lost')], kb: [] })).toBeNull();
      expect(useToastStore.getState().toasts[0]?.title).toContain("You can't open any of the sources this question was asked in.");
    }
  });
});
