/**
 * The scope a search sends, worked out as a chat question's is. Inside a project the search sends the
 * project's id and its sources (or the narrowing picked in the chat); with an agent, or outside a project, the
 * composer's filters as before.
 */
import { describe, expect, it } from 'vitest';
import { searchScopeOf, type SearchScopeState } from '../search-scope';

const PROJECT = {
  projectId: 'p-alpha',
  knowledgeDefaults: { apps: ['app-1'], kb: ['kb-1'], records: ['folder-1'] },
};

function state(overrides: Partial<SearchScopeState> = {}): SearchScopeState {
  return {
    settings: { filters: { apps: ['elsewhere'], kb: [] } },
    activeSlotId: null,
    slots: {},
    projectScope: PROJECT,
    projectKnowledgeScope: null,
    projectKnowledgeScopeRestoredFor: null,
    activeProjectId: null,
    ...overrides,
  };
}

describe('searchScopeOf', () => {
  it("outside a project leaves out a picked source the person can't open", () => {
    const closed = { name: '', nodeType: 'app', connector: 'KB', unavailable: true };
    const out = searchScopeOf(
      state({ projectScope: null, settings: { filters: { apps: ['lost', 'open'], kb: [] } }, collectionMetaCache: { lost: closed } }),
      null
    );
    expect(out).toEqual({ filters: { apps: ['open'], kb: [] } });
  });

  it('inside a project with nothing narrowed sends its id and no source, which the server expands to the whole project', () => {
    expect(searchScopeOf(state(), null)).toEqual({ projectId: 'p-alpha', filters: { apps: [], kb: [] } });
  });

  // A project at the 200-source limit plus a person filter was refused when its defaults were copied into the request.
  it("never spends the request's id limit on the project's own sources", () => {
    const full = { projectId: 'p-alpha', knowledgeDefaults: { apps: Array.from({ length: 200 }, (_, i) => `app-${i}`), kb: [] } };
    const out = searchScopeOf(state({ projectScope: full }), null);
    expect(out.filters).toEqual({ apps: [], kb: [] });
  });

  it('sends the narrowing picked in the chat instead of the whole project', () => {
    const out = searchScopeOf(state({ projectKnowledgeScope: { apps: ['app-1'], kb: [] } }), null);
    expect(out).toEqual({ projectId: 'p-alpha', filters: { apps: ['app-1'], kb: [] } });
  });

  it("takes the open chat's project first, as a chat question does", () => {
    const out = searchScopeOf(state({ activeSlotId: 's1', slots: { s1: { projectId: 'p-slot' } } }), null);
    expect(out.projectId).toBe('p-slot');
  });

  it("does not pair the open chat's project with another project's narrowing", () => {
    const out = searchScopeOf(
      state({
        activeSlotId: 's1',
        slots: { s1: { projectId: 'p-slot' } },
        projectKnowledgeScope: { apps: ['app-1'], kb: [] },
      }),
      null,
    );
    expect(out).toEqual({ projectId: 'p-slot', filters: { apps: [], kb: [] } });
  });

  it("a chat in a project whose sources have not loaded yet sends no source, which the server reads as the whole project", () => {
    const out = searchScopeOf(
      state({ projectScope: null, activeSlotId: 's1', slots: { s1: { projectId: 'p-slot' } } }),
      null,
    );
    expect(out).toEqual({ projectId: 'p-slot', filters: { apps: [], kb: [] } });
  });

  it('uses what was picked for a project before its details load, and only for that project', () => {
    const search = (projectId: string, picked: { apps: string[]; kb: string[] }) =>
      searchScopeOf(
        state({
          projectScope: null,
          activeSlotId: 's1',
          slots: { s1: { projectId } },
          projectKnowledgeScope: picked,
          projectKnowledgeScopeRestoredFor: 'p-slot',
        }),
        null,
      );
    expect(search('p-slot', { apps: ['app-1'], kb: [] })).toEqual({ projectId: 'p-slot', filters: { apps: ['app-1'], kb: [] } });
    expect(search('p-slot', { apps: [], kb: [] })).toMatchObject({ noSources: true });
    expect(search('p-other', { apps: ['app-1'], kb: [] })).toEqual({ projectId: 'p-other', filters: { apps: [], kb: [] } });
  });

  it('asks outside any project once the chat was moved out of the one the page still holds', () => {
    const slots = { s1: { convId: 'c1', projectId: null, conversationProjectId: null } };
    const out = searchScopeOf(state({ activeSlotId: 's1', slots, activeProjectId: 'p-alpha' }), null);
    expect(out).toEqual({ filters: { apps: ['elsewhere'], kb: [] } });
  });

  it("a new chat on a project's page whose details have not loaded, or failed to, still searches only that project", () => {
    const out = searchScopeOf(state({ projectScope: null, activeProjectId: 'p-url' }), null);
    expect(out).toEqual({ projectId: 'p-url', filters: { apps: [], kb: [] } });
  });

  it('every source turned off is not nothing picked: it says so, and the server searches only the project files', () => {
    const out = searchScopeOf(state({ projectKnowledgeScope: { apps: [], kb: [] } }), null);
    expect(out).toEqual({ projectId: 'p-alpha', filters: { apps: [], kb: [] }, noSources: true });
    expect(searchScopeOf(state(), null)).not.toHaveProperty('noSources');
  });

  it("never sends the stand-in of a source the person can't open, and says so when only that is left on", () => {
    const hidden = 'hidden-0123456789abcdef';
    expect(searchScopeOf(state({ projectKnowledgeScope: { apps: ['app-1'], kb: [], records: [hidden] } }), null)).toEqual({
      projectId: 'p-alpha',
      filters: { apps: ['app-1'], kb: [] },
    });
    expect(searchScopeOf(state({ projectKnowledgeScope: { apps: [], kb: [], records: [hidden] } }), null)).toEqual({
      projectId: 'p-alpha',
      filters: { apps: [], kb: [] },
      noSources: true,
    });
  });

  it('with an agent sends no project, as a chat with an agent does', () => {
    expect(searchScopeOf(state(), 'agent-1')).toEqual({ filters: { apps: ['elsewhere'], kb: [] } });
  });

  it("outside a project sends the composer's filters and no project, as before", () => {
    expect(searchScopeOf(state({ projectScope: null }), null)).toEqual({ filters: { apps: ['elsewhere'], kb: [] } });
  });
});
