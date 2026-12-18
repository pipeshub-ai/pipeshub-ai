import { buildAssistantApiFilters, type ChatKnowledgeFilters } from '@/chat/types';
import type { ProjectChatScope } from '@/chat/store';

/** The parts of the chat store a search reads its scope from. */
export interface SearchScopeState {
  settings: { filters: ChatKnowledgeFilters };
  activeSlotId: string | null;
  slots: Record<string, { projectId?: string | null } | undefined>;
  projectScope: Pick<ProjectChatScope, 'projectId' | 'knowledgeDefaults'> | null;
  projectKnowledgeScope: ChatKnowledgeFilters | null;
  /** The project in the page's URL: known before the project's details load, and after they fail to. */
  activeProjectId: string | null;
}

/** The scope fields of a `POST /api/v1/search` body. */
export interface SearchScopeFields {
  filters: ChatKnowledgeFilters;
  /** Set inside a project: the server then searches only the project's sources. */
  projectId?: string;
}

/**
 * What a search sends for its scope, worked out as a chat's question is (`buildStreamChatRequestForSlot`).
 *
 * Inside a project (and not with an agent) the composer shows the project's sources, not the global filters,
 * so the search sends the project's id and the project's own sources, or the narrowing picked for this
 * chat (`projectKnowledgeScope`; `null` is the whole project). The server checks the project and keeps the
 * search inside it whatever is sent. Anywhere else the composer's filters are sent, as before.
 */
export function searchScopeOf(state: SearchScopeState, agentId: string | null): SearchScopeFields {
  if (agentId) return { filters: buildAssistantApiFilters(state.settings.filters) };
  const projectScope = state.projectScope;
  const slot = state.activeSlotId ? state.slots[state.activeSlotId] : undefined;
  const projectId = slot?.projectId ?? projectScope?.projectId ?? state.activeProjectId ?? null;
  if (!projectId) return { filters: buildAssistantApiFilters(state.settings.filters) };
  // Before the project's sources have loaded, nothing is picked: the server reads that as the whole project.
  const knowledge = projectScope
    ? (state.projectKnowledgeScope ?? projectScope.knowledgeDefaults)
    : { apps: [], kb: [] };
  return { filters: buildAssistantApiFilters(knowledge), projectId };
}
