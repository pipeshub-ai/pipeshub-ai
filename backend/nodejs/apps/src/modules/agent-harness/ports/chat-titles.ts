/**
 * The titles of an org's chats, for an admin page that names chats its
 * records hold by id (AUDITUI). A chat that is deleted or erased, or not this
 * org's, is absent from the answer; one without a title maps to ''.
 */
export interface ChatTitleReader {
  /** With `viewerId`, each title as that person may read it (`ChatTitleView`); one they may not maps to ''. */
  titles(
    orgId: string,
    sessionIds: readonly string[],
    viewerId?: string,
  ): Promise<Map<string, string>>;
}

/** A chat's title as `viewerId` may read it, from the chat as stored; none: not theirs to read. */
export type ChatTitleView = (
  title: string | undefined,
  session: object,
  viewerId: string,
) => string | undefined;
