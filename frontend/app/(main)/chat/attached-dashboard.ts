import type { OwnDashboard } from '@/app/(main)/dashboards/types';
import { StreamError } from '@/lib/api/stream-errors';
import type { ChatSlot, StreamChatRequest } from './types';

/** Why a turn with a dashboard was not taken: it is not there or not the person's, a newer version saved it, it names something they can't open, or nobody can tell just now. */
export type DashboardProblem = 'gone' | 'newer' | 'hidden' | 'later';

interface Chats {
  slots: Record<string, ChatSlot>;
  addressDashboardId: string | null;
}

/**
 * The dashboard that the next turn of a chat is about ("Edit in chat"). A new chat takes it from the address, so that a reload before
 * the first question keeps it; a chat holds its own until the person takes it away. The built-in assistant only.
 */
export function attachedDashboardOf(state: Chats, slotId: string | null): string | null {
  const slot = slotId ? state.slots[slotId] : undefined;
  if (slot?.threadAgentId) return null;
  if (slot?.dashboardId !== undefined) return slot.dashboardId;
  return slot?.convId ? null : state.addressDashboardId;
}

/** The same, as far as the page can tell from the dashboard itself. Null also when it only can't be read just now: the server looks for itself. */
export function dashboardProblemIn({ withheld, definition }: Pick<OwnDashboard, 'withheld' | 'definition'>): DashboardProblem | null {
  if (withheld === 'not_visible') return 'hidden';
  return definition && definition.tiles.every((tile) => tile.type !== undefined) ? null : 'newer';
}

/** Nothing of such a turn is stored, so its question goes back to the box. Null: the turn failed for another reason. */
export function dashboardProblemOf(error: unknown, request: Pick<StreamChatRequest, 'dashboardId'>): DashboardProblem | null {
  if (!request.dashboardId || !(error instanceof StreamError)) return null;
  // The chat may be what is gone, and says 404 too.
  if (error.status === 404) return error.reasonCode === 'dashboard_not_found' ? 'gone' : null;
  if (error.status === 503) return error.reasonCode === 'unavailable' ? 'later' : null;
  if (error.status !== 409) return null;
  if (error.reasonCode === 'newer_version') return 'newer';
  return error.reasonCode === 'not_all_visible' ? 'hidden' : null;
}
