import type { MessagePart } from './types';

/** A dashboard the answer suggests to the person who asked. */
export interface DashboardSuggestion {
  proposalId: string;
  /** Sent back word for word; null once its words went with a deleted record it named. */
  definition: Record<string, unknown> | null;
  /** It changes a dashboard the person has, and was made from this version of it. */
  changes?: { dashboardId: string; baseVersion: number };
}

/** The suggestions of an answer, in its order. The server gives them to nobody but its asker. */
export function dashboardSuggestions(parts: MessagePart[] | undefined): DashboardSuggestion[] {
  const found = new Map<string, DashboardSuggestion>();
  for (const { type, proposalId, definition, dashboardId, baseVersion } of parts ?? []) {
    if (type !== 'dashboard_proposal' || typeof proposalId !== 'string' || !proposalId) continue;
    found.set(proposalId, {
      proposalId,
      definition: definition?.schemaVersion === undefined ? null : definition,
      ...(typeof dashboardId === 'string' && typeof baseVersion === 'number' ? { changes: { dashboardId, baseVersion } } : {}),
    });
  }
  return [...found.values()];
}

/** The dashboard that an answer suggested to change: asked again, it is about the same one. */
export const changedIn = (parts: MessagePart[] | undefined): string | undefined =>
  dashboardSuggestions(parts).find(({ changes }) => changes)?.changes?.dashboardId;
