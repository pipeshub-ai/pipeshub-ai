import type { OwnedForHandover } from '../../conversation/types';
import type { StoreSession } from '../durable-transaction';
import { pickHarnessStore } from '../stores';
import * as mongo from './mongo';
import { PgOrgDeletionData } from './pg';
import type { OrgDeletionData } from './types';

export type { OrgDeletionData, OwnedForHandover };

const MONGO: OrgDeletionData = {
  earliestActiveAdmin: mongo.earliestActiveAdmin,
  setAccountDisabled: mongo.setAccountDisabled,
  ownedConversations: mongo.ownedConversations,
  transferConversations: mongo.transferConversations,
  markConversationsErased: mongo.markConversationsErased,
};

let pg: PgOrgDeletionData | undefined;

/** A person's deletion's data on the selected document store. */
export const orgDeletionData = (): OrgDeletionData =>
  pickHarnessStore<OrgDeletionData>('agent-harness/org-deletion', {
    mongo: () => MONGO,
    postgres: () => (pg ??= new PgOrgDeletionData()),
  });

export const earliestActiveAdmin = (
  orgId: string,
  except: string,
  tx?: StoreSession,
): Promise<string | null> =>
  orgDeletionData().earliestActiveAdmin(orgId, except, tx);
export const setAccountDisabled = (
  orgId: string,
  userId: string,
  disabled: boolean,
): Promise<void> =>
  orgDeletionData().setAccountDisabled(orgId, userId, disabled);
export const ownedConversations = (
  orgId: string,
  userId: string,
  tx?: StoreSession,
): Promise<OwnedForHandover[]> =>
  orgDeletionData().ownedConversations(orgId, userId, tx);
export const transferConversations = (
  orgId: string,
  fromUserId: string,
  sessionIds: readonly string[],
  toUserId: string,
  tx: StoreSession,
): Promise<string[]> =>
  orgDeletionData().transferConversations(
    orgId,
    fromUserId,
    sessionIds,
    toUserId,
    tx,
  );
export const markConversationsErased = (
  orgId: string,
  sessionIds: readonly string[],
  now: number,
  tx: StoreSession,
): Promise<void> =>
  orgDeletionData().markConversationsErased(orgId, sessionIds, now, tx);
