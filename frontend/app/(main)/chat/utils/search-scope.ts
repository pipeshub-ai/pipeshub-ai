import { buildAssistantApiFilters, type ChatKnowledgeFilters } from '@/chat/types';
import type { ProjectChatScope } from '@/chat/store';
import { hasAnyFilter } from '@/chat/utils/tree-selection';

/** The parts of the chat store a search reads its scope from. */
export interface SearchScopeState {
  settings: { filters: ChatKnowledgeFilters };
  activeSlotId: string | null;
  slots: Record<string, { projectId?: string | null } | undefined>;
  projectScope: Pick<ProjectChatScope, 'projectId'> | null;
  projectKnowledgeScope: ChatKnowledgeFilters | null;
  /** The project the pick was handed over or restored for, while its details have not loaded. */
  projectKnowledgeScopeRestoredFor: string | null;
  /** The project in the page's URL: known before the project's details load, and after they fail to. */
  activeProjectId: string | null;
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
 * composer's filters are sent, as before.
 */
export function searchScopeOf(state: SearchScopeState, agentId: string | null): SearchScopeFields {
  if (agentId) return { filters: buildAssistantApiFilters(state.settings.filters) };
  // The project the pick was made in, also while its details have not loaded.
  const projectScope = state.projectScope ?? { projectId: state.projectKnowledgeScopeRestoredFor };
  const slot = state.activeSlotId ? state.slots[state.activeSlotId] : undefined;
  const projectId = slot?.projectId ?? state.projectScope?.projectId ?? state.activeProjectId ?? null;
  if (!projectId) return { filters: buildAssistantApiFilters(state.settings.filters) };
  const picked = projectScope?.projectId === projectId ? state.projectKnowledgeScope : null;
  return {
    filters: buildAssistantApiFilters(picked ?? { apps: [], kb: [] }),
    projectId,
    ...(picked && !hasAnyFilter(picked) ? { noSources: true as const } : {}),
  };
}
