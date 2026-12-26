import { beforeEach, describe, expect, it } from 'vitest';
import { useChatStore } from '@/chat/store';
import type { AppliedFilterNode, AppliedFilters } from '@/chat/types';
import { appliedFiltersFromNodes, filtersFromAppliedFilters, filtersToRestore, replayComposerFilters, resendApplied, resendScope, restoreAppliedFilters } from '../restore-applied-filters';
import { useComposerFiltersStore } from '@/chat/stores/composer-filters-store';

const node = (id: string, name: string, nodeType: string, connector: string) => ({ id, name, nodeType, connector });

const APPLIED: AppliedFilters = {
  apps: [node('jira-1', 'Jira', 'app', 'Jira'), node('alpha', 'GS-Alpha', 'app', 'KB')],
  kb: [],
  recordGroups: [node('group-1', 'Project PT', 'recordGroup', 'Jira')],
  records: [node('folder-1', 'A', 'folder', 'KB'), node('file-1', 'b1.md', 'record', 'KB')],
};

beforeEach(() => {
  useChatStore.getState().setFilters({ apps: [], kb: [] });
  useChatStore.getState().setAgentKnowledgeScope(null);
  useChatStore.getState().setProjectScope(null);
});

describe('filtersFromAppliedFilters', () => {
  it('brings back every kind of selected node', () => {
    expect(filtersFromAppliedFilters(APPLIED)).toEqual({
      apps: ['jira-1', 'alpha'],
      kb: [],
      recordGroups: ['group-1'],
      records: ['folder-1', 'file-1'],
    });
  });

  it('leaves out the sources the question named with @: they scoped that question only', () => {
    const named = { ...node('eng', 'Engineering Handbook', 'app', 'KB'), mentioned: true };
    const file = { ...node('file-2', 'runbook.md', 'record', 'KB'), mentioned: true };
    const applied: AppliedFilters = { apps: [named, node('jira-1', 'Jira', 'app', 'Jira')], kb: [], records: [file] };
    expect(filtersFromAppliedFilters(applied)).toEqual({ apps: ['jira-1'], kb: [], recordGroups: [], records: [] });
    restoreAppliedFilters({ apps: [named], kb: [] }, false);
    expect(useChatStore.getState().settings.filters.apps).toEqual([]);
  });

  it('keeps a source the question named with @ that the chat had selected too', () => {
    const both = { ...node('eng', 'Engineering Handbook', 'app', 'KB'), mentioned: true, picked: true };
    const named = { ...node('file-2', 'runbook.md', 'record', 'KB'), mentioned: true };
    const applied: AppliedFilters = { apps: [both], kb: [], records: [named] };
    restoreAppliedFilters(applied, false);
    expect(useChatStore.getState().settings.filters).toMatchObject({ apps: ['eng'], records: [] });
    expect(useChatStore.getState().collectionNamesCache.eng).toBe('Engineering Handbook');

    useChatStore.getState().setAgentKnowledgeScope(null);
    restoreAppliedFilters(applied, true);
    expect(useChatStore.getState().agentKnowledgeScope).toEqual({ apps: ['eng'], kb: [] });

    // It says what a project chat was on, so no older question is asked.
    const latest: AppliedFilters = { apps: [both], kb: [] };
    expect(filtersToRestore([{ apps: [], kb: [] }, latest], true)).toBe(latest);
    restoreAppliedFilters({ ...latest, narrowed: true }, false, 'project-1');
    expect(useChatStore.getState().projectKnowledgeScope).toEqual({ apps: ['eng'], kb: [] });
  });

  describe('a source that was deleted since', () => {
    const gone = { ...node('old', 'Old handbook', 'app', 'KB'), deleted: true };
    const jira = node('jira-1', 'Jira', 'app', 'Jira');

    it('stays picked in a plain chat as one that can not be opened, without its name', () => {
      restoreAppliedFilters({ apps: [gone, jira], kb: [] }, false);
      const { settings, collectionMetaCache } = useChatStore.getState();
      expect(settings.filters.apps).toEqual(['old', 'jira-1']);
      expect(collectionMetaCache.old).toMatchObject({ name: '', unavailable: true });
      expect(collectionMetaCache['jira-1'].unavailable).toBeUndefined();
    });

    it('is not picked again when the question only named it with @', () => {
      restoreAppliedFilters({ apps: [{ ...gone, mentioned: true }], kb: [] }, false);
      expect(useChatStore.getState().settings.filters.apps).toEqual([]);
    });

    it("is left out of an agent's and a project's chat", () => {
      restoreAppliedFilters({ apps: [gone, jira], kb: [] }, true);
      expect(useChatStore.getState().agentKnowledgeScope?.apps).toEqual(['jira-1']);
      restoreAppliedFilters({ apps: [gone, jira], kb: [] }, false, 'p1');
      expect(useChatStore.getState().projectKnowledgeScope?.apps).toEqual(['jira-1']);
    });
  });

  it('keeps a collection that was sent under apps', () => {
    expect(filtersFromAppliedFilters({ apps: [node('alpha', 'GS-Alpha', 'app', 'KB')], kb: [] }).apps).toEqual([
      'alpha',
    ]);
  });

  it('moves a collection an older message stored under kb to apps', () => {
    const legacy: AppliedFilters = {
      apps: [node('jira-1', 'Jira', 'app', 'Jira')],
      kb: [node('alpha', 'GS-Alpha', 'app', 'KB')],
    };
    expect(filtersFromAppliedFilters(legacy)).toEqual({
      apps: ['jira-1', 'alpha'],
      kb: [],
      recordGroups: [],
      records: [],
    });
  });

  it('brings back a record that was selected alone, as such', () => {
    const applied: AppliedFilters = { apps: [], kb: [], recordsExact: [node('file-1', 'a1-1', 'record', 'KB')] };
    expect(filtersFromAppliedFilters(applied)).toEqual({
      apps: [], kb: [], recordGroups: [], records: [], recordsExact: ['file-1'],
    });
    restoreAppliedFilters(applied, false);
    const store = useChatStore.getState();
    expect(store.settings.filters.recordsExact).toEqual(['file-1']);
    expect(store.collectionNamesCache['file-1']).toBe('a1-1');
  });

  it('drops the single Collections app that older chats stored', () => {
    const legacy: AppliedFilters = { apps: [node('knowledgeBase_org-1', 'Collections', 'app', 'KB')], kb: [] };
    expect(filtersFromAppliedFilters(legacy).apps).toEqual([]);
  });
});

describe('restoreAppliedFilters', () => {
  it('sets the composer selection and the names its pills need', () => {
    restoreAppliedFilters(APPLIED, false);
    const store = useChatStore.getState();
    expect(store.settings.filters).toEqual({
      apps: ['jira-1', 'alpha'],
      kb: [],
      recordGroups: ['group-1'],
      records: ['folder-1', 'file-1'],
    });
    expect(store.collectionNamesCache['folder-1']).toBe('A');
    expect(store.collectionMetaCache['file-1']).toEqual({ name: 'b1.md', nodeType: 'record', connector: 'KB' });
    expect(store.agentKnowledgeScope).toBeNull();
  });

  it('narrows a saved-agent chat to its apps and collections, kept apart', () => {
    const applied: AppliedFilters = {
      apps: [node('jira-1', 'Jira', 'app', 'Jira')],
      kb: [node('alpha', 'GS-Alpha', 'app', 'KB')],
    };
    restoreAppliedFilters(applied, true);
    const store = useChatStore.getState();
    expect(store.agentKnowledgeScope).toEqual({ apps: ['jira-1'], kb: ['alpha'] });
    expect(store.settings.filters).toEqual({ apps: [], kb: [] });
  });

  // What the API sends someone a chat was shared with for a node they cannot read
  // (backend viewer-redaction `restrictedRef`): no id.
  const restricted = { redacted: true, reason: 'no_access', name: 'Restricted source' } as unknown as AppliedFilterNode;

  it('opens a shared agent chat whose knowledge the viewer cannot read', () => {
    const applied: AppliedFilters = {
      apps: [restricted, node('jira-1', 'Jira', 'app', 'Jira')],
      kb: [restricted],
      records: [restricted],
    };
    expect(() => restoreAppliedFilters(applied, true)).not.toThrow();
    const store = useChatStore.getState();
    expect(store.agentKnowledgeScope).toEqual({ apps: ['jira-1'], kb: [] });
    expect(store.collectionNamesCache).not.toHaveProperty('undefined');
  });

  it('opens a shared chat whose filters the viewer cannot read', () => {
    const applied: AppliedFilters = { apps: [restricted], kb: [], recordGroups: [restricted] };
    expect(() => restoreAppliedFilters(applied, false)).not.toThrow();
    expect(useChatStore.getState().settings.filters).toEqual({ apps: [], kb: [], recordGroups: [], records: [] });
  });

  it('leaves a project chat on its own sources when they were not narrowed, whatever the question lists or names', () => {
    const named = { ...node('kb-1', 'Specs', 'app', 'KB'), mentioned: true };
    for (const applied of [
      { apps: [named], kb: [], narrowed: false },
      { apps: [node('app-1', 'Jira', 'app', 'Jira')], kb: [], narrowed: false },
      // Stored before the question said so: it only names a source.
      { apps: [named], kb: [] },
    ]) {
      useChatStore.getState().setProjectKnowledgeScope({ apps: [], kb: [] });
      restoreAppliedFilters(applied, false, 'project-1');
      expect(useChatStore.getState().projectKnowledgeScope).toBeNull();
    }
  });

  it('goes back past older questions that only name sources to the one that says what the project chat was on', () => {
    const named: AppliedFilters = { apps: [{ ...node('kb-1', 'Specs', 'app', 'KB'), mentioned: true }], kb: [] };
    const allOff: AppliedFilters = { apps: [], kb: [] };
    const jira: AppliedFilters = { apps: [node('jira-1', 'Jira', 'app', 'Jira')], kb: [] };
    // A question without stored filters says nothing either.
    expect(filtersToRestore([jira, allOff, undefined, named, named], true)).toBe(allOff);
    expect(filtersToRestore([allOff, jira, named], true)).toBe(jira);
    // Also as the latest one: a web search leaves the chat's sources as they were.
    expect(filtersToRestore([allOff, jira, undefined], true)).toBe(jira);
    expect(filtersToRestore([jira, undefined], false)).toBeUndefined();
    // Nothing before it says: the project's own sources.
    expect(filtersToRestore([undefined, named], true)).toBe(named);
    // The latest question decides when it says so itself, and outside a project always.
    expect(filtersToRestore([allOff, { ...named, narrowed: false }], true)).toEqual({ ...named, narrowed: false });
    expect(filtersToRestore([undefined], true)).toBeUndefined();
    expect(filtersToRestore([allOff, named], false)).toBe(named);
    expect(filtersToRestore([], true)).toBeUndefined();

    restoreAppliedFilters(filtersToRestore([allOff, named], true), false, 'project-1');
    expect(useChatStore.getState().projectKnowledgeScope).toEqual({ apps: [], kb: [] });
  });

  it('keeps every source off in a project chat whose question was asked that way and named one', () => {
    restoreAppliedFilters({ apps: [{ ...node('kb-1', 'Specs', 'app', 'KB'), mentioned: true }], kb: [], narrowed: true }, false, 'project-1');
    expect(useChatStore.getState().projectKnowledgeScope).toEqual({ apps: [], kb: [] });
  });

  it('narrows a project chat in its own scope, not the main composer filters', () => {
    restoreAppliedFilters(APPLIED, false, 'p1');
    const store = useChatStore.getState();
    expect(store.projectKnowledgeScope).toEqual({
      apps: ['jira-1', 'alpha'],
      kb: [],
      recordGroups: ['group-1'],
      records: ['folder-1', 'file-1'],
    });
    expect(store.settings.filters).toEqual({ apps: [], kb: [] });
  });
});

describe('appliedFiltersFromNodes', () => {
  it('puts each node under the key its type is sent with', () => {
    const nodes = [
      node('alpha', 'GS-Alpha', 'app', 'KB'),
      node('group-1', 'Project PT', 'recordGroup', 'Jira'),
      node('folder-1', 'A', 'folder', 'KB'),
      node('file-1', 'b1.md', 'record', 'KB'),
    ];
    expect(filtersFromAppliedFilters(appliedFiltersFromNodes(nodes))).toEqual({
      apps: ['alpha'],
      kb: [],
      recordGroups: ['group-1'],
      records: ['folder-1', 'file-1'],
    });
  });
});

describe('restoreAppliedFilters: an agent chat with no scope of its own', () => {
  it('opens on the agent\'s own sources when the question carried no scope (an API caller sent no filters)', () => {
    useChatStore.getState().setAgentKnowledgeScope({ apps: ['stale'], kb: [] });
    restoreAppliedFilters(undefined, true);
    expect(useChatStore.getState().agentKnowledgeScope).toBeNull();
    useChatStore.getState().setAgentKnowledgeScope({ apps: ['stale'], kb: [] });
    restoreAppliedFilters(null, true);
    expect(useChatStore.getState().agentKnowledgeScope).toBeNull();
  });

  it('opens on the agent\'s own sources when every list is empty, as older API questions were stored', () => {
    useChatStore.getState().setAgentKnowledgeScope({ apps: ['stale'], kb: [] });
    restoreAppliedFilters({ apps: [], kb: [], recordGroups: [], records: [], recordsExact: [] }, true);
    expect(useChatStore.getState().agentKnowledgeScope).toBeNull();
  });

  it('opens on the agent\'s own sources when the only sources were named with @ in that question', () => {
    const named = { ...node('eng', 'Engineering Handbook', 'app', 'KB'), mentioned: true };
    restoreAppliedFilters({ apps: [named], kb: [] }, true);
    expect(useChatStore.getState().agentKnowledgeScope).toBeNull();
  });

  it('keeps a narrowed scope, also one an API caller sent as ids without names', () => {
    restoreAppliedFilters({ apps: [], kb: [{ id: 'kb-1' } as AppliedFilterNode] }, true);
    const store = useChatStore.getState();
    expect(store.agentKnowledgeScope).toEqual({ apps: [], kb: ['kb-1'] });
    expect(store.collectionNamesCache).not.toHaveProperty('kb-1');
  });

  it("restores a list the question left out as the agent's own sources of that kind, and an empty one as none", () => {
    useChatStore.setState({ agentKnowledgeDefaults: { apps: ['jira-1'], kb: ['kb-9'] } });
    try {
      restoreAppliedFilters({ kb: [{ id: 'kb-1' }] } as unknown as AppliedFilters, true);
      expect(useChatStore.getState().agentKnowledgeScope).toEqual({ apps: ['jira-1'], kb: ['kb-1'] });
      restoreAppliedFilters({ kb: [] } as unknown as AppliedFilters, true);
      expect(useChatStore.getState().agentKnowledgeScope).toEqual({ apps: ['jira-1'], kb: [] });
      restoreAppliedFilters({ apps: [], kb: [{ id: 'kb-1' } as AppliedFilterNode] }, true);
      expect(useChatStore.getState().agentKnowledgeScope).toEqual({ apps: [], kb: ['kb-1'] });
      // A selection below app level is the whole scope: a list left out is none, as the server reads it.
      restoreAppliedFilters({ records: [{ id: 'r-1' }] } as unknown as AppliedFilters, true);
      expect(useChatStore.getState().agentKnowledgeScope).toEqual({ apps: [], kb: [], records: ['r-1'] });
    } finally {
      useChatStore.setState({ agentKnowledgeDefaults: { apps: [], kb: [] } });
    }
  });

  it("resends a list an agent question left out as the agent's own (Regenerate, Try again, Ask again), not as none", () => {
    useChatStore.setState({ agentKnowledgeDefaults: { apps: ['jira-1'], kb: ['kb-9'] } });
    try {
      const partial = { kb: [{ id: 'kb-1' }] } as unknown as AppliedFilters;
      expect(resendScope(partial, true)).toEqual({ apps: ['jira-1'], kb: ['kb-1'] });
      expect(resendScope({ apps: [], kb: [] }, true)).toEqual({ apps: [], kb: [] });
      expect(resendScope(partial, false)).toEqual({ apps: [], kb: ['kb-1'] });
      expect(resendScope({ records: [{ id: 'r-1' }] } as unknown as AppliedFilters, true)).toEqual({ apps: [], kb: [], records: ['r-1'] });
    } finally {
      useChatStore.setState({ agentKnowledgeDefaults: { apps: [], kb: [] } });
    }
  });

  it('sends again only the sources that have an id', () => {
    const closed = { redacted: true, name: 'Restricted source' } as unknown as AppliedFilterNode;
    const applied: AppliedFilters = { apps: [closed, node('jira-1', 'Jira', 'app', 'Jira')], kb: [closed] };
    expect(resendScope(applied, false)).toEqual({ apps: ['jira-1'], kb: [] });
    expect(resendApplied({ ...applied, people: [] })).toEqual({ apps: [applied.apps![1]], kb: [], people: [] });
    expect(resendApplied({ kb: [] } as unknown as AppliedFilters), 'a list left out stays left out').toEqual({ kb: [] });
  });

  it("inherits a left-out list with the nodes its limited sources are searched as, and only those of that kind", () => {
    useChatStore.setState({
      agentKnowledgeDefaults: { apps: ['jira-1'], kb: ['kb-9'], recordGroups: ['kb-folder'], records: ['drive-r1'] },
      agentChatConnectors: [{ id: 'drive-r1', label: 'Plan.docx', connectorKind: 'DRIVE', source: { id: 'drive-1', label: 'Drive', kind: 'DRIVE' } }],
      agentKnowledgeCollectionRows: [{ id: 'kb-folder', name: 'Specs', nodeType: 'folder', source: { id: 'kb-7', label: 'Wiki', kind: 'KB' } }],
    });
    try {
      restoreAppliedFilters({ kb: [{ id: 'kb-1' }] } as unknown as AppliedFilters, true);
      expect(useChatStore.getState().agentKnowledgeScope).toEqual({ apps: ['jira-1'], kb: ['kb-1'], records: ['drive-r1'] });
      expect(resendScope({ apps: [{ id: 'jira-1' }] } as unknown as AppliedFilters, true)).toEqual({
        apps: ['jira-1'],
        kb: ['kb-9'],
        recordGroups: ['kb-folder'],
      });
    } finally {
      useChatStore.setState({ agentKnowledgeDefaults: { apps: [], kb: [] }, agentChatConnectors: [], agentKnowledgeCollectionRows: [] });
    }
  });

  it("reads the agent's collections sent under apps as its kb, so no other collection is added", () => {
    useChatStore.setState({ agentKnowledgeDefaults: { apps: ['jira-1'], kb: ['K1', 'K2'] } });
    try {
      const sent = { apps: [{ id: 'K1' }] } as unknown as AppliedFilters;
      restoreAppliedFilters(sent, true);
      expect(useChatStore.getState().agentKnowledgeScope).toEqual({ apps: [], kb: ['K1'] });
      expect(resendScope(sent, true)).toEqual({ apps: [], kb: ['K1'] });
    } finally {
      useChatStore.setState({ agentKnowledgeDefaults: { apps: [], kb: [] } });
    }
  });

  it('reads a limited collection sent under apps as kb too, adding no other collection or folder', () => {
    useChatStore.setState({
      agentKnowledgeDefaults: { apps: ['jira-1'], kb: ['K2'], records: ['F'] },
      agentKnowledgeCollectionRows: [
        { id: 'F', name: 'Specs', nodeType: 'folder', source: { id: 'K1', label: 'Wiki', kind: 'KB' } },
        { id: 'K2', name: 'Handbook' },
      ],
    });
    try {
      const sent = { apps: [{ id: 'K1' }] } as unknown as AppliedFilters;
      restoreAppliedFilters(sent, true);
      expect(useChatStore.getState().agentKnowledgeScope).toEqual({ apps: [], kb: ['K1'] });
      expect(resendScope(sent, true)).toEqual({ apps: [], kb: ['K1'] });
    } finally {
      useChatStore.setState({ agentKnowledgeDefaults: { apps: [], kb: [] }, agentKnowledgeCollectionRows: [] });
    }
  });

  it('keeps a newer question sent with every source off as none; only an older row reopens on the agent\'s', () => {
    restoreAppliedFilters({ apps: [], kb: [] }, true);
    expect(useChatStore.getState().agentKnowledgeScope).toEqual({ apps: [], kb: [] });
    restoreAppliedFilters({ apps: [], kb: [], recordGroups: [], records: [] }, true);
    expect(useChatStore.getState().agentKnowledgeScope).toBeNull();
  });

  it('keeps a shared chat narrowed to sources the viewer cannot read narrowed, not widened to the agent\'s', () => {
    const restricted = { redacted: true, reason: 'no_access', name: 'Restricted source' } as unknown as AppliedFilterNode;
    restoreAppliedFilters({ apps: [restricted], kb: [] }, true);
    expect(useChatStore.getState().agentKnowledgeScope).toEqual({ apps: [], kb: [] });
  });

  it('leaves the composer filters of a chat without an agent alone when the question carried no scope', () => {
    useChatStore.getState().setFilters({ apps: ['jira-1'], kb: [] });
    restoreAppliedFilters(undefined, false);
    expect(useChatStore.getState().settings.filters.apps).toEqual(['jira-1']);
  });
});

describe('replayComposerFilters (TS-UIC-05)', () => {
  const composer = () => useComposerFiltersStore.getState();
  const everyone = () => true;
  beforeEach(() => useComposerFiltersStore.setState({ bySlot: {} }));

  it('replays the latest question as chips', () => {
    replayComposerFilters('s1', [
      { messageType: 'user_query', appliedFilters: { apps: [], kb: [], people: [{ roles: ['author'], ids: ['u-arjun'], labels: ['Arjun Rao'] }] } },
      { messageType: 'bot_response' },
      {
        messageType: 'user_query',
        appliedFilters: {
          apps: [],
          kb: [],
          people: [{ roles: ['author'], ids: ['u-priya'], labels: ['Priya Shah'] }],
        },
      },
      { messageType: 'bot_response' },
    ], everyone);
    expect(composer().get('s1').people).toEqual([{ id: 'u-priya', name: 'Priya Shah' }]);
  });

  it("a card's reply does not replace the filters of the question it answers", () => {
    replayComposerFilters('s1', [
      { messageType: 'user_query', appliedFilters: { apps: [], kb: [], people: [{ roles: ['author'], ids: ['u-arjun'], labels: ['Arjun Rao'] }] } },
      { messageType: 'bot_response' },
      { messageType: 'user_query', content: 'User selections: Q3' },
      { messageType: 'user_query', content: 'Tool approval: approve' },
    ], everyone);
    expect(composer().get('s1').people).toEqual([{ id: 'u-arjun', name: 'Arjun Rao' }]);
  });

  it('a latest question without filters replays none, even if an earlier one had them', () => {
    replayComposerFilters('s1', [
      { messageType: 'user_query', appliedFilters: { apps: [], kb: [], people: [{ roles: ['author'], ids: ['u-arjun'], labels: ['Arjun Rao'] }] } },
      { messageType: 'user_query' },
    ], everyone);
    expect(composer().get('s1').people).toEqual([]);
  });

  it("another person's shared turn (people removed by the server) replays no filter", () => {
    replayComposerFilters('s1', [{ messageType: 'user_query', appliedFilters: { apps: [], kb: [] } }], everyone);
    expect(composer().get('s1').people).toEqual([]);
  });

  it('replays into the slot it was given only', () => {
    replayComposerFilters('s1', [{ messageType: 'user_query', appliedFilters: { apps: [], kb: [], people: [{ roles: ['author'], ids: ['u-arjun'], labels: ['Arjun Rao'] }] } }], everyone);
    expect(composer().get('s2').people).toEqual([]);
  });

  it("replays the viewer's own latest question, not a newer one another person asked", () => {
    const people = (id: string) => [{ roles: ['author'], ids: [id], labels: [id] }];
    replayComposerFilters(
      's1',
      [
        { _id: 'q1', messageType: 'user_query', appliedFilters: { apps: [], kb: [], people: people('mine') } },
        { _id: 'q2', messageType: 'user_query', appliedFilters: { apps: [], kb: [], people: people('theirs') } },
      ],
      (msg) => msg._id === 'q1',
    );
    expect(composer().get('s1').people).toEqual([{ id: 'mine', name: 'mine' }]);
  });

  it('replays nothing when none of the questions is the viewer\'s own', () => {
    replayComposerFilters(
      's1',
      [{ _id: 'q2', messageType: 'user_query', appliedFilters: { apps: [], kb: [], people: [{ roles: ['author'], ids: ['theirs'], labels: ['theirs'] }] } }],
      () => false,
    );
    expect(composer().get('s1').people).toEqual([]);
  });
});
