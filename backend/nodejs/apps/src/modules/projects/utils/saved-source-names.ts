import type { IAppliedFilterNode } from '../../enterprise_search/types/conversation.interfaces';
import type { IProjectAppliedFilters } from '../types/project.interfaces';

/** The display lists of a project's sources, each of which names them. */
export const PROJECT_SOURCE_KEYS = [
  'apps',
  'kb',
  'recordGroups',
  'records',
] as const;

/**
 * A saved source sent back without a name (the caller was sent it nameless, because they can't open it) keeps the
 * name saved for it: an edit by someone who can't open a source neither learns nor loses its name. A new source still
 * needs one. Returns the entries to save, or the first id that has no name to keep.
 */
export function keepSavedSourceNames(
  incoming: IProjectAppliedFilters,
  saved: IProjectAppliedFilters | undefined,
): { appliedFilters: IProjectAppliedFilters } | { missingName: string } {
  const savedNames = new Map<string, string>();
  for (const key of PROJECT_SOURCE_KEYS) {
    for (const node of saved?.[key] ?? []) {
      if (node.id && node.name) savedNames.set(node.id, node.name);
    }
  }
  const out: IProjectAppliedFilters = {};
  for (const key of PROJECT_SOURCE_KEYS) {
    const nodes = incoming[key];
    if (nodes === undefined) continue;
    const kept: IAppliedFilterNode[] = [];
    for (const node of nodes) {
      const name = node.name || savedNames.get(node.id);
      if (!name) return { missingName: node.id };
      kept.push({
        id: node.id,
        name,
        nodeType: node.nodeType,
        connector: node.connector,
      });
    }
    out[key] = kept;
  }
  return { appliedFilters: out };
}
