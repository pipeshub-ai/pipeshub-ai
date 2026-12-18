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
    activeProjectId: null,
    ...overrides,
  };
}

describe('searchScopeOf', () => {
  it("inside a project sends its id and its whole scope when nothing is narrowed (null is the whole project)", () => {
    expect(searchScopeOf(state(), null)).toEqual({
      projectId: 'p-alpha',
      filters: { apps: ['app-1'], kb: ['kb-1'], records: ['folder-1'] },
    });
  });

  it('sends the narrowing picked in the chat instead of the whole project', () => {
    const out = searchScopeOf(state({ projectKnowledgeScope: { apps: ['app-1'], kb: [] } }), null);
    expect(out).toEqual({ projectId: 'p-alpha', filters: { apps: ['app-1'], kb: [] } });
  });

  it("takes the open chat's project first, as a chat question does", () => {
    const out = searchScopeOf(state({ activeSlotId: 's1', slots: { s1: { projectId: 'p-slot' } } }), null);
    expect(out.projectId).toBe('p-slot');
  });

  it("a chat in a project whose sources have not loaded yet sends no source, which the server reads as the whole project", () => {
    const out = searchScopeOf(
      state({ projectScope: null, activeSlotId: 's1', slots: { s1: { projectId: 'p-slot' } } }),
      null,
    );
    expect(out).toEqual({ projectId: 'p-slot', filters: { apps: [], kb: [] } });
  });

  it("a new chat on a project's page whose details have not loaded, or failed to, still searches only that project", () => {
    const out = searchScopeOf(state({ projectScope: null, activeProjectId: 'p-url' }), null);
    expect(out).toEqual({ projectId: 'p-url', filters: { apps: [], kb: [] } });
  });

  it('with an agent sends no project, as a chat with an agent does', () => {
    expect(searchScopeOf(state(), 'agent-1')).toEqual({ filters: { apps: ['elsewhere'], kb: [] } });
  });

  it("outside a project sends the composer's filters and no project, as before", () => {
    expect(searchScopeOf(state({ projectScope: null }), null)).toEqual({ filters: { apps: ['elsewhere'], kb: [] } });
  });
});
