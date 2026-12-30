/**
 * The store pieces a build may replace at start-up, as the store suites install them, so the suites test what the build
 * runs: the org erase repository of a document store and the organisation walk on PostgreSQL. A build that replaces them
 * replaces this one file. Also the list context its list guard sets, for handler tests that call a list route directly, and
 * how a chat is shared with a person on PostgreSQL, for suites that write the row themselves.
 */
import type { PgStack } from '../stores/pg-store-harness';
import type { ConversationRequestContext } from '../../src/modules/enterprise_search/services/conversation/http/conversation-context';
import { getOrgEraseRepository, setOrgEraseRepository, type OrgEraseRepository } from '../../src/libs/repositories/org-erase';
import { newObjectId } from '../../src/libs/repositories/ids';
import { PgIdentityPort } from '../../src/libs/repositories/identity/pg';

/** The org erase repository for this document store, as the application's factory gives it. */
export function editionOrgEraseRepository(docStore: 'mongo' | 'postgres'): OrgEraseRepository | null {
  const was = process.env.DOC_STORE;
  process.env.DOC_STORE = docStore;
  try {
    setOrgEraseRepository();
    return getOrgEraseRepository();
  } finally {
    if (was === undefined) delete process.env.DOC_STORE;
    else process.env.DOC_STORE = was;
    setOrgEraseRepository();
  }
}

/** The identity port whose `nextOrgId` walks the organisations on PostgreSQL. */
export const EditionPgIdentityPort = PgIdentityPort;

/** What this build's list guard sets for a list route, in place of the guard (`setConversationContext`): the caller's own chats. */
export const editionListContext: (caller: { orgId: string; userId: string }) => Omit<ConversationRequestContext, 'caller'> =
  () => ({ listFilter: { $and: [] } });

/** The row that shares a chat with a person on PostgreSQL (statement and values), and the table that keeps it. */
export const shareRowPut = (orgId: string, sessionId: string, userId: string, level: 'read' | 'write'): [string, unknown[]] => [
  `INSERT INTO conversation.chat_session_members (org_id, session_id, user_id, access_level, pos, entry_id)
  SELECT $1::text, $2::conversation.oid24, $3::conversation.oid24, $4::text, count(*)::int, $5::conversation.oid24
    FROM conversation.chat_session_members WHERE org_id = $1::text AND session_id = $2::conversation.oid24`,
  [orgId, sessionId, userId, level, newObjectId()],
];
export const SHARE_ROW_TABLE = 'conversation.chat_session_members';

/** Where this build keeps repositories of its own, each choosing its store as those under src/libs/repositories do. */
export const EDITION_REPOSITORY_ROOTS: string[] = [];

/** Gives the person every right this build has besides the role, so that a refusal comes from the role. There are none here. */
export const editionGiveEveryRight: (stack: PgStack | undefined, orgId: string, userId: string) => Promise<void> =
  async () => undefined;
