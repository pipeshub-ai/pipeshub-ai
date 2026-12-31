import type { MessageLabelRow } from './types';

/**
 * What `listMessageLabels` reads of a stored message: the fields the reader check uses, no more. A turn reads this
 * for every answer of its chat, so citations, tool output, reasoning, files and feedback stay in the store. The text
 * and steps (`content`, `parts`) are read: a label is relied on only while its hash matches them. What its run read
 * (`sourcesRead`) is read: for a reader who did not ask, it and the steps must allow the answer too. Who asked
 * (`requestedBy`, `authorUserId`, `senderId`) is read: without it a row reads as its chat owner's. The card a question
 * answers (`answersCard`), the option ids it picked (`answers`) and whether it was typed while a card was open
 * (`openCardReply`) are read: a share counts a person's message as words every member reads only when it answers none.
 * The agents a row is kept to (`agentUsersOnly`) are read: whoever can't use one of them is given nothing of the row.
 */
export const MESSAGE_LABEL_FIELDS = [
  '_id',
  'sessionId',
  'orgId',
  'seq',
  'messageType',
  'content',
  'parts',
  'labelVer',
  'provenance',
  'labelHistory',
  'sourcesRead',
  'sourcesGiven',
  'copied',
  'requestedBy',
  'authorUserId',
  'senderId',
  'runId',
  'respondingAgentKey',
  'sharedFrom',
  'removedFrom',
  'again',
  'consent',
  'consentTo',
  'createdAt',
  'removedAt',
  'answersCard',
  'answers',
  'openCardReply',
  'agentUsersOnly',
] as const satisfies ReadonlyArray<keyof MessageLabelRow>;

type Holds<T extends true> = T;

/** Fails to compile when the row type gains a field this list does not read: the check would get it as absent. */
export type MessageLabelFieldsCoverTheRow = Holds<
  [
    Exclude<keyof MessageLabelRow, (typeof MESSAGE_LABEL_FIELDS)[number]>,
  ] extends [never]
    ? true
    : false
>;

/** What the rule on an answer's own steps reads of a step (`turnLabelMayLack`), beside its sub-steps. */
export const STEP_KEYS = ['type', 'toolName', 'status', 'dryRun'] as const;
