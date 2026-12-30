import { describe, expect, it } from 'vitest';
import type { ProjectChatScope } from '@/chat/store';
import { projectMentionPlace, projectMentionRoots, projectScopeIds } from '../project-mention-scope';

const scope: ProjectChatScope = {
  projectId: 'proj',
  connectors: [
    { id: 'jira', label: 'Team Jira', connectorKind: 'Jira' },
    { id: 'space', label: 'Design space', connectorKind: 'Confluence', nodeType: 'recordGroup' },
  ],
  knowledgeCollectionRows: [
    { id: 'specs', name: 'Specs', sourceType: 'KB' },
    { id: 'folder-1', name: 'Briefs', sourceType: 'KB', nodeType: 'folder' },
  ],
  knowledgeDefaults: { apps: ['jira'], kb: ['specs'], recordGroups: ['space'], records: ['folder-1'] },
  linkedKnowledgeBaseId: 'files',
  toolGroups: [],
  mcpGroups: [],
  toolCatalogFullNames: [],
};

describe('projectMentionRoots', () => {
  it("lists the project's connectors, collections and narrower nodes with their kinds", () => {
    expect(projectMentionRoots(scope)).toEqual([
      { id: 'jira', name: 'Team Jira', nodeType: 'app', connector: 'Jira' },
      { id: 'space', name: 'Design space', nodeType: 'recordGroup', connector: 'Confluence' },
      { id: 'specs', name: 'Specs', nodeType: 'app', connector: 'KB' },
      { id: 'folder-1', name: 'Briefs', nodeType: 'folder', connector: 'KB' },
    ]);
  });

  it("leaves out a source the person can't open", () => {
    const closed = { id: 'hidden-1', label: '', connectorKind: '', nodeType: 'hidden', unavailable: true };
    expect(projectMentionRoots({ ...scope, connectors: [...scope.connectors, closed] })).toEqual(projectMentionRoots(scope));
  });

  it('lists a source once', () => {
    const twice = { ...scope, knowledgeCollectionRows: [...scope.knowledgeCollectionRows, { id: 'jira', name: 'Jira again' }] };
    expect(projectMentionRoots(twice).filter((node) => node.id === 'jira')).toHaveLength(1);
  });
});

describe('projectMentionPlace', () => {
  const ids = projectScopeIds(scope);

  it("counts the project's own collection as in scope", () => {
    expect(ids.has('files')).toBe(true);
    expect(ids.has('jira')).toBe(true);
  });

  it('is inside for a source of the project and for what lies under one', () => {
    expect(projectMentionPlace('specs', ids, {})).toBe('inside');
    expect(projectMentionPlace('rec', ids, { rec: { name: 'r', nodeType: 'record', connector: '', ancestorIds: ['files', 'f'] } })).toBe('inside');
    expect(projectMentionPlace('page', ids, { page: { name: 'p', nodeType: 'record', connector: '', ancestorIds: ['conf', 'space'] } })).toBe('inside');
  });

  it('is outside for a known place elsewhere, or a node the user cannot open', () => {
    expect(projectMentionPlace('x', ids, { x: { name: 'x', nodeType: 'record', connector: '', ancestorIds: ['other-app'] } })).toBe('outside');
    expect(projectMentionPlace('app', ids, { app: { name: 'a', nodeType: 'app', connector: '', ancestorIds: [] } })).toBe('outside');
    expect(projectMentionPlace('gone', ids, { gone: { name: '', nodeType: 'record', connector: '', ancestorIds: [], unavailable: true } })).toBe('outside');
  });

  it('is unknown while the place is not known', () => {
    expect(projectMentionPlace('new', ids, {})).toBe('unknown');
    expect(projectMentionPlace('named', ids, { named: { name: 'n', nodeType: 'record', connector: '' } })).toBe('unknown');
  });
});
