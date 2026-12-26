/**
 * The parts of the conversation write seam a build adds (`tests/libs/repositories/support/conversation-stores.ts`): the
 * directories that hold its own pieces of the conversation repository, what each of their writing functions owes the
 * change stream, and the places that start a conversation. A directory named here is held to the seam's rules like the
 * repository's own package: every function that writes is listed with its duty, and one said to write its change rows
 * must call one. A build that adds pieces replaces this one file.
 */
import type { SeamWriteDuty } from '../libs/repositories/support/conversation-stores';

export interface EditionConversationSeam {
  /** Source directories (relative to `src/`, ending in `/`) that are part of the conversation repository. */
  dirs: readonly string[];
  /** What each of their writing functions owes the change stream, by `path::function`. */
  duties: Readonly<Record<string, SeamWriteDuty>>;
  /** Functions of the repository's own package whose writes the build moved into one of its own (listed in `duties`), with where. */
  replaced: Readonly<Record<string, string>>;
  /** Functions that start a new conversation (`path::function` → why), for `conversation-copy-paths.test.ts`. */
  newConversations: Readonly<Record<string, string>>;
}

export const EDITION_CONVERSATION_SEAM: EditionConversationSeam = { dirs: [], duties: {}, replaced: {}, newConversations: {} };
