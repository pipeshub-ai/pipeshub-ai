import { getUserIdFromToken } from '@/lib/utils/jwt';
import type { ChatSlot } from '../types';
import { buildDraftKey } from './composer-draft';

/**
 * Where the box of a slot's chat keeps its text. A send reads it before it goes: once the session is over nobody is
 * signed in, and the text it could not send is kept there for the next sign-in.
 */
export function draftKeyOfSlot(slot: Pick<ChatSlot, 'convId' | 'threadAgentId'>): string | null {
  return buildDraftKey({ userId: getUserIdFromToken(), convId: slot.convId, agentId: slot.threadAgentId });
}
