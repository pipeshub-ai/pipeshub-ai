import {
  conversationExtensions,
  useConversationExtensions,
} from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions';

/**
 * Rows as stored where an extension would show their sources its own way, with the access check it was wired with at
 * boot: here `configureVisibility` alone says what a reader opens. Every other extension stays. Returns what puts it back.
 */
export const sourcesAsStored = (): (() => void) => {
  const before = conversationExtensions();
  useConversationExtensions({
    ...before,
    views: { ...before.views, viewSources: async (rows) => rows },
  });
  return () => useConversationExtensions(before);
};
