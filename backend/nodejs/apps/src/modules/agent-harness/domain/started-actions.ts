import type { JournalEvent } from './journal';

/** A step of a stored answer, as far as it tells of an action. */
export interface StoredStep {
  type: string;
  /** The text, and a message's files. */
  content?: string;
  attachments?: unknown;
  /** Of a message in a copied answer: the person who added it, when it was not the copy's owner. */
  askedBy?: string;
  /** A call that acted (`IMessagePart.approved`). */
  approved?: boolean;
  parts?: StoredStep[];
}

/** The answer to be generated again, as it is stored. */
export interface StoredAnswer {
  /** The run that wrote it: the harness's, or the chat loop's own, which has no journal. */
  runId?: string | null;
  parts?: StoredStep[] | null;
  /** Who asked for it; absent: the chat's owner. */
  askedBy?: string;
  /** What the other models of a comparison answered to the same question (`comparedAnswers`). */
  compared?: StoredAnswer[];
  /** One of those models is still answering. */
  comparing?: boolean;
  /** A failed try to generate it again, which left it as it was, carried out an action (`withFailedTries`). */
  actedSince?: boolean;
  /**
   * Of an answer copied from another chat: what that chat knew of its actions (`withToldAction`). Else `yes` when a
   * failed try to generate it again acted (`markAnswerActed`).
   */
  metadata?: { ranAction?: ToldAction } | null;
}

/** What a copied answer tells: that it ran an action, or that nobody could say when it was copied. */
export type ToldAction = 'yes' | 'unknown';

/**
 * In the metadata of a chat's stored failure: the try to generate its message again carried out an action first. In
 * that of an answer: a `ToldAction`.
 */
export const RAN_ACTION = 'ranAction';

/**
 * The copy of an answer with what its own chat knew of its actions. A copy names no run, and the failed tries stay
 * behind. It says only that there was an action, never which.
 */
export const withToldAction = <T extends { metadata?: object | null }>(
  copy: T,
  told: ToldAction | undefined,
): T =>
  told === undefined
    ? copy
    : { ...copy, metadata: { ...copy.metadata, [RAN_ACTION]: told } };

/** A chat's stored failure, as far as it tells of an action. */
interface StoredFailure {
  messageId?: unknown;
  metadata?: ReadonlyMap<string, unknown> | Readonly<Record<string, unknown>>;
}

/** `answer` with what the chat's stored failures tell of tries to generate it again: its own row says nothing of them. */
export const withFailedTries = (
  answer: StoredAnswer & { _id: unknown },
  failures: readonly StoredFailure[] | null | undefined,
): StoredAnswer =>
  (failures ?? []).some(
    ({ messageId, metadata }) =>
      String(messageId) === String(answer._id) &&
      (metadata instanceof Map
        ? metadata.get(RAN_ACTION)
        : (metadata as Record<string, unknown> | undefined)?.[RAN_ACTION]) ===
        true,
  )
    ? { ...answer, actedSince: true }
    : answer;

/** Node's fact in a run's journal that an approval made a schedule. */
export const SCHEDULE_CREATED_EVENT = 'x.pipeshub.schedule.created';

/** What a run's journal is read for to know whether it started an action. */
export const STARTED_ACTION_EVENTS: readonly string[] = [
  'run.admitted',
  'tool.intent',
  'child.spawned',
  'interaction.explained',
  'interaction.resolved',
  'egress.allowed',
  SCHEDULE_CREATED_EVENT,
];

/** Sending to a website from a run's sandbox: the approval opens the site and the code sends, so no call says it. */
const SITE_UPLOAD_TOOL = 'pipeshub@egress/site_upload';

/**
 * Whether a person's answer to a card let the run act where its intent cannot say so: a website it may send to, or a
 * tool of an MCP server, which itself says whether its tool only reads.
 */
export function allowedOnCard(events: readonly JournalEvent[]): boolean {
  const cards = new Set(
    events
      .filter(({ type, data }) => {
        const toolId = data?.['toolId'];
        return (
          type === 'interaction.explained' &&
          (toolId === SITE_UPLOAD_TOOL ||
            (typeof toolId === 'string' && toolId.startsWith('mcp@')))
        );
      })
      .map((event) => event.data?.['interactionId']),
  );
  return events.some(
    (event) =>
      event.type === 'interaction.resolved' &&
      event.data?.['decision'] === 'approved' &&
      cards.has(event.data['interactionId']),
  );
}

/**
 * Whether the run's sandbox sent something to a website, whoever allowed the site and whenever: the proxy reports the
 * use of each one. A host-level connection cannot be looked into, so it counts as sending.
 */
export const sentToSite = (events: readonly JournalEvent[]): boolean =>
  events.some(({ type, data }) => {
    const site = data?.['site'] as
      { access?: unknown; use?: unknown } | null | undefined;
    return (
      type === 'egress.allowed' &&
      (site?.use === 'write' || site?.access === 'host-level')
    );
  });

/**
 * PipesHub's own tools whose write or code stays with the answer, so making it again repeats nothing outside the chat:
 * the files it makes for the chat, a database query (it only reads, and saves its rows as a file of the chat), packages
 * for the run's own sandbox, and the coding agent, which has only the sandbox, images and the web to read. That agent
 * works inside its parent's run, whose journal holds the hand-off alone, so any other such agent counts by what it
 * could do. By full id, which no connector's or MCP server's tool can have.
 */
const STAYS_IN_CHAT_TOOLS: ReadonlySet<unknown> = new Set([
  'pipeshub@artifacts/save_artifact',
  'pipeshub@artifacts/update_artifact',
  'pipeshub@artifacts/promote_artifact',
  'pipeshub@image_generator/generate_image',
  'pipeshub@sql/execute_sql_query',
  'pipeshub@sandbox/install_packages',
  'pipeshub@agents/coding_agent',
]);

/**
 * Whether a call's `tool.intent` is an action's: it writes, or it runs something that reaches outside the run's own
 * sandbox, and its result does not stay with the answer. The intent is journaled once the call is allowed and right
 * before it is made, so a call that was denied or never answered has none, and one that failed, or whose outcome nobody
 * knows, has one. Who allowed it, a person now or a choice saved earlier, makes no difference.
 */
export function startsAction(
  intent: Readonly<Record<string, unknown>>,
): boolean {
  const { effect, sink, allowedBy, toolId } = intent;
  if (effect === 'read' || effect === 'workspace') return false;
  if (STAYS_IN_CHAT_TOOLS.has(toolId)) return false;
  if (effect !== 'execute') return true;
  const egress = (sink as { egress?: unknown } | null | undefined)?.egress;
  return egress !== 'none' && allowedBy !== 'own_sandbox';
}

/** The calls (`invocationId`) a run's intents say were actions. */
export const actionsIn = (events: readonly JournalEvent[]): unknown[] =>
  events
    .filter(
      (event) => event.type === 'tool.intent' && startsAction(event.data ?? {}),
    )
    .map((event) => event.data?.['invocationId']);

/** The calls a dry run recorded and never made (G-03). */
export const callsNeverMade = (
  outcomes: readonly JournalEvent[],
): ReadonlySet<unknown> =>
  new Set(
    outcomes
      .filter((event) => (event.data?.['shadow'] ?? null) !== null)
      .map((event) => event.data?.['invocationId']),
  );
