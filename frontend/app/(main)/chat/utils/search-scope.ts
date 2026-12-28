import { buildAssistantApiFilters, type ChatKnowledgeFilters, type CollectionMeta } from '@/chat/types';
import { inNoProject, projectOfChat, type ProjectChatScope } from '@/chat/store';
import { withoutClosedSources } from '@/chat/utils/open-scope';
import { hasAnyFilter } from '@/chat/utils/tree-selection';

/** The parts of the chat store a search reads its scope from. */
export interface SearchScopeState {
  settings: { filters: ChatKnowledgeFilters };
  activeSlotId: string | null;
  slots: Record<string, { convId?: string | null; projectId?: string | null; conversationProjectId?: string | null } | undefined>;
  projectScope: Pick<ProjectChatScope, 'projectId'> | null;
  projectKnowledgeScope: ChatKnowledgeFilters | null;
  /** The project the pick was handed over or restored for, while its details have not loaded. */
  projectKnowledgeScopeRestoredFor: string | null;
  /** The project in the page's URL: known before the project's details load, and after they fail to. */
  activeProjectId: string | null;
  /** Says which picked sources the person can't open any more. */
  collectionMetaCache?: Record<string, CollectionMeta>;
}

/** The scope fields of a `POST /api/v1/search` body. */
export interface SearchScopeFields {
  filters: ChatKnowledgeFilters;
  /** Set inside a project: the server then searches only the project's sources. */
  projectId?: string;
  /** Inside a project, every source turned off: unlike nothing picked, the server searches only the project's files. */
  noSources?: true;
}

/**
 * What a search sends for its scope, worked out as a chat's question is (`buildStreamChatRequestForSlot`).
 *
 * Inside a project (and not with an agent) the composer shows the project's sources, not the global filters,
 * so the search sends the project's id and only what the caller picked for this chat (`projectKnowledgeScope`).
 * Nothing picked (`null`) sends no source: the server expands that to the whole project, so the project's own
 * sources never count against the request's id limit. Every source turned off is not nothing picked: it sends
 * `noSources`, so only the project's own files are searched. The narrowing is sent only with the project it was
 * picked in. The server checks the project and keeps the search inside it whatever is sent. Anywhere else the
 * composer's filters are sent, without the sources the person can't open; with none left, `runSearch` asks nothing.
 */
export function searchScopeOf(state: SearchScopeState, agentId: string | null): SearchScopeFields {
  if (agentId) return { filters: buildAssistantApiFilters(state.settings.filters) };
  // The project the pick was made in, also while its details have not loaded.
  const projectScope = state.projectScope ?? { projectId: state.projectKnowledgeScopeRestoredFor };
  const slot = state.activeSlotId ? state.slots[state.activeSlotId] : undefined;
  const projectId = projectOfChat(state, slot) ?? (inNoProject(slot) ? null : state.activeProjectId);
  if (!projectId) {
    return { filters: buildAssistantApiFilters(withoutClosedSources(state.settings.filters, state.collectionMetaCache ?? {})) };
  }
  const picked = projectScope?.projectId === projectId ? state.projectKnowledgeScope : null;
  const filters = buildAssistantApiFilters(picked ?? { apps: [], kb: [] });
  return {
    filters,
    projectId,
    // Also when all that is left on is a source the person can't open: that is not nothing picked.
    ...(picked && !hasAnyFilter(filters) ? { noSources: true as const } : {}),
  };
}
