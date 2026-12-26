import type { ProjectChatScope } from '@/chat/store';
import type { CollectionMeta } from '@/chat/types';
import { HIDDEN_NODE_TYPE } from '@/chat/project-types';
import type { MentionNode } from '@/chat/utils/node-mentions';

/**
 * The sources a project lists, as the `@` menu's roots: connectors and collections first, then narrower nodes. One the
 * person can't open is left out: there is nothing in it to name.
 */
export function projectMentionRoots(scope: ProjectChatScope): MentionNode[] {
  const roots: MentionNode[] = [];
  const seen = new Set<string>();
  const add = (node: MentionNode) => {
    if (!node.id || node.nodeType === HIDDEN_NODE_TYPE || seen.has(node.id)) return;
    seen.add(node.id);
    roots.push(node);
  };
  for (const row of scope.connectors) {
    add({ id: row.id, name: row.label, nodeType: row.nodeType || 'app', connector: row.connectorKind ?? '' });
  }
  for (const row of scope.knowledgeCollectionRows) {
    add({ id: row.id, name: row.name, nodeType: row.nodeType || 'app', connector: row.sourceType || 'KB' });
  }
  return roots;
}

export type ProjectMentionPlace = 'inside' | 'outside' | 'unknown';

/**
 * Whether a named node lies in the project: it is one of `scopeIds` (the project's sources and its own collection) or
 * sits under one. Only a known place, or a refused lookup, says outside; a node whose place is not known yet is
 * `unknown`, and the server bounds it either way.
 */
export function projectMentionPlace(
  id: string,
  scopeIds: ReadonlySet<string>,
  metaCache: Readonly<Record<string, CollectionMeta | undefined>>,
): ProjectMentionPlace {
  if (scopeIds.has(id)) return 'inside';
  const meta = metaCache[id];
  if (meta?.ancestorIds?.some((ancestor) => scopeIds.has(ancestor))) return 'inside';
  if (meta?.unavailable) return 'outside';
  return meta?.ancestorIds ? 'outside' : 'unknown';
}

/** The ids a project chat's question may name: the project's sources and its own collection. */
export function projectScopeIds(scope: ProjectChatScope): Set<string> {
  const ids = new Set(projectMentionRoots(scope).map((node) => node.id));
  if (scope.linkedKnowledgeBaseId) ids.add(scope.linkedKnowledgeBaseId);
  return ids;
}
