import { asMongoSession, asMongoTx } from '../durable-transaction/mongo';
import {
  getConversationRepository,
  type NewCitation,
  type NewMessage,
  type ChatSessionDto,
} from '../../conversation';
import { withTheirOwners } from '../../conversation/hand-overs/rows';
import type { Tx } from '../../uow';
import {
  cameWithThreadText,
  holdsThreadText,
} from '../../../utils/thread-text';
import { takenOver } from '../chat-session-repository/mongo';
import { parseTurnLabel } from '../../../../modules/agent-harness/domain/turn-labels';
import { ClientSession, Types } from 'mongoose';
import {
  EXCLUDE_AGENT,
  ONLY_AGENT,
} from '../../../../modules/enterprise_search/constants/constants';
import { conversationExtensions } from '../../../../modules/enterprise_search/services/conversation/conversation-extensions';
import { finishedReplies } from '../../../../modules/enterprise_search/utils/finished-replies';
import { splitQuotedSelection } from '../../../../modules/enterprise_search/utils/quoted-selection';
import { ChatSession } from '../../../../modules/enterprise_search/schema/chat.session.schema';
import {
  ChatSessionMessage,
  NOT_REMOVED,
} from '../../../../modules/enterprise_search/schema/chat.session.message.schema';
import {
  sessionParticipantsOf,
  ParticipantFields,
} from '../session-roles/mongo';
import { MAJORITY_WRITE } from '../durable-transaction/mongo';
import { AgentSessionForkModel } from './schema/session-forks.schema';
import {
  copiedParts,
  ForkCitationData,
  ForkCitationLink,
  ForkKey,
  forkRecordId,
  ForkResult,
  ForkSourceMessage,
} from '../../../../modules/agent-harness/domain/session-forks';
import {
  withFailedTries,
  type StoredAnswer,
} from '../../../../modules/agent-harness/domain/started-actions';
import { CopyUncheckedError } from '../../../../modules/agent-harness/domain/errors';
import { EMPTY_LEDGER } from '../../../../modules/agent-harness/domain/session-import';
import { SessionExecutionScope } from '../../../../modules/agent-harness/ports/chat-session-repository';
import {
  ForkAlreadyCommittedError,
  ForkCommit,
  ForkRecord,
  ForkSource,
  SessionForkStore,
} from '../../../../modules/agent-harness/ports/session-forks';
import {
  isEmptied,
  withMemoryWord,
} from '../../../../modules/enterprise_search/utils/viewer-redaction';
import {
  answersACard,
  withheldCardAnswer,
} from '../../../../modules/enterprise_search/services/conversation/privacy/visibility';

type Json = Record<string, unknown>;

const isObject = (value: unknown): value is Json =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

const COPIED_FIELDS = [
  'contentFormat',
  'status',
  'confidence',
  'followUpQuestions',
  'modelInfo',
  'appliedFilters',
  'metadata',
  'label',
  'sourcesRead',
  'sourcesGiven',
] as const;

/** A stored citation's own content, without the document's bookkeeping. */
function citationData(stored: unknown): ForkCitationData | null {
  if (!isObject(stored)) return null;
  const metadata = isObject(stored['metadata'])
    ? { ...stored['metadata'] }
    : {};
  delete metadata['_id'];
  return {
    content: typeof stored['content'] === 'string' ? stored['content'] : '',
    chunkIndex:
      typeof stored['chunkIndex'] === 'number' ? stored['chunkIndex'] : 0,
    citationType:
      typeof stored['citationType'] === 'string' ? stored['citationType'] : '',
    metadata,
  };
}

type StoredId = { toString(): string } | null | undefined;

/**
 * Who sent a stored message. A harness row names its sender (`senderId`). A row the chat loop wrote names its asker
 * instead: a question or note its author (`authorUserId`), an answer whoever asked for it (`requestedBy`). Only a row
 * with none of these is the owner's (null), as every other reader of the chat counts it; reading `senderId` alone
 * would copy another member's turn into the owner's fork as the owner's own.
 */
function senderOf(message: Json): StoredId {
  // An ObjectId or a string: either prints as the id.
  const senderId = message['senderId'] as StoredId;
  if (senderId != null) return senderId;
  const type = message['messageType'];
  return (
    type === 'user_query' || type === 'note'
      ? message['authorUserId']
      : message['requestedBy']
  ) as StoredId;
}

/** What an answer's run replied before its last reply; none for a transcript that marks no last reply. */
function earlierOf(message: Json): ForkSourceMessage['earlier'] {
  const parts =
    message['messageType'] === 'bot_response' && Array.isArray(message['parts'])
      ? (message['parts'] as unknown[]).map((part) =>
          isObject(part) ? part : null,
        )
      : [];
  if (
    !parts.some((part) => part?.['type'] === 'text' && part['isFinal'] === true)
  )
    return undefined;
  const earlier = finishedReplies(parts).map((part) => {
    const content = typeof part['content'] === 'string' ? part['content'] : '';
    if (part['type'] === 'text') return { type: 'text' as const, content };
    return {
      type: 'user_input' as const,
      content,
      othersContent: conversationExtensions().views.addedText(
        splitQuotedSelection(content).question,
      ),
      ...(typeof part['messageSeq'] === 'number' && {
        messageSeq: part['messageSeq'],
      }),
      ...(typeof part['askedBy'] === 'string' && { askedBy: part['askedBy'] }),
      ...(Array.isArray(part['attachments']) && {
        attachments: part['attachments'] as unknown[],
      }),
    };
  });
  return earlier.length > 0 ? earlier : undefined;
}

/** A copy is stored at its original's time: the same words said then, not new ones (MEM-V2 V1.1 contentKey). */
export const copiedAt = (fields: {
  createdAt?: number;
}): { createdAt?: Date } =>
  fields.createdAt !== undefined
    ? { createdAt: new Date(fields.createdAt) }
    : {};

/** `failures`: the chat's stored ones, which tell of tries to generate an answer again. */
export function sourceMessage(
  message: Json,
  failures: ChatSessionDto['conversationErrors'],
): ForkSourceMessage {
  const fields: Json = {};
  for (const field of COPIED_FIELDS) {
    if (message[field] !== undefined && message[field] !== null) {
      fields[field] = message[field];
    }
  }
  if (cameWithThreadText(message)) fields['carriedThread'] = true;
  const createdAt =
    message['createdAt'] instanceof Date ||
    typeof message['createdAt'] === 'string'
      ? new Date(message['createdAt']).getTime()
      : Number.NaN;
  if (Number.isFinite(createdAt)) fields['createdAt'] = createdAt;
  const citations: ForkCitationLink[] = [];
  for (const entry of Array.isArray(message['citations'])
    ? (message['citations'] as unknown[])
    : []) {
    if (!isObject(entry)) continue;
    const data = citationData(entry['citationId']);
    // A citation whose stored document is gone has nothing to copy.
    if (data === null) continue;
    citations.push({
      data,
      ...(typeof entry['relevanceScore'] === 'number'
        ? { relevanceScore: entry['relevanceScore'] }
        : {}),
      ...(typeof entry['excerpt'] === 'string'
        ? { excerpt: entry['excerpt'] }
        : {}),
      ...(typeof entry['context'] === 'string'
        ? { context: entry['context'] }
        : {}),
    });
  }
  const sender = senderOf(message);
  const earlier = earlierOf(message);
  const id = message['_id'] as StoredId;
  const writer = message['respondingAgentKey'];
  return {
    ...(id != null ? { id: String(id) } : {}),
    messageType: String(message['messageType']),
    senderId: sender == null ? null : String(sender),
    ...(typeof writer === 'string' &&
      writer !== '' && { respondingAgentKey: writer }),
    content: typeof message['content'] === 'string' ? message['content'] : '',
    ...(answersACard(message) && {
      othersContent: String(withheldCardAnswer(message)['content']),
    }),
    citations,
    fields: fields,
    ...(earlier !== undefined && { earlier }),
    label: parseTurnLabel(message['label']),
    ...(message['messageType'] === 'bot_response' && {
      stored: withFailedTries(
        message as unknown as StoredAnswer & { _id: unknown },
        failures,
      ),
    }),
    ...(message['copied'] === true ? { copied: true } : {}),
    ...(isEmptied(message) && { emptied: true as const }),
    ...(holdsThreadText(message) && { holdsThread: true as const }),
  };
}

/**
 * The messages of a chat as a copy reads them, from either store; `unchecked` when what it has to say of one could not
 * be read. `failures` as `sourceMessage` takes them.
 */
export const sourceMessages = async (
  orgId: string,
  rows: readonly object[],
  failures: ChatSessionDto['conversationErrors'],
): Promise<Pick<ForkSource, 'messages' | 'unchecked'>> => {
  const messagesOf = (told: readonly object[]): ForkSourceMessage[] =>
    told.map((row) => sourceMessage(row as Json, failures));
  try {
    return { messages: messagesOf(await withMemoryWord(orgId, rows)) };
  } catch (error) {
    if (!(error instanceof CopyUncheckedError)) throw error;
    return { messages: messagesOf(rows), unchecked: true };
  }
};

const citationIdAt = (
  created: ReadonlyArray<{ _id: unknown }>,
  index: number,
): unknown => {
  const citation = created[index];
  if (citation === undefined)
    throw new Error('A copied citation was not written');
  return citation._id;
};

const recordOf = (document: {
  forkSessionId: string;
  result: ForkResult | null;
}): ForkRecord => ({
  forkSessionId: document.forkSessionId,
  result: document.result ?? null,
});

/**
 * The conversation side of "continue privately" (SS3) on MongoDB: reads the
 * source conversation with its citations, and in the fork's transaction
 * writes the new conversation (owned by the forker, not shared, no project),
 * its messages and new citation documents, and marks the request done.
 */
export class HarnessSessionForkStore implements SessionForkStore<Tx> {
  async find(key: ForkKey): Promise<ForkRecord | null> {
    const record = await AgentSessionForkModel.findById(forkRecordId(key))
      .read('primary')
      .lean();
    return record === null ? null : recordOf(record);
  }

  async begin(
    key: ForkKey,
    newSessionId: string,
    now: number,
  ): Promise<ForkRecord> {
    const record = await AgentSessionForkModel.findOneAndUpdate(
      { _id: forkRecordId(key) },
      {
        $setOnInsert: {
          orgId: key.orgId,
          sourceSessionId: key.sourceSessionId,
          actorId: key.actorId,
          forkSessionId: newSessionId,
          result: null,
          createdAt: now,
          completedAt: null,
        },
      },
      { upsert: true, returnDocument: 'after', ...MAJORITY_WRITE },
    ).lean();
    return recordOf(record);
  }

  async source(scope: SessionExecutionScope): Promise<ForkSource | null> {
    if (
      ![scope.sessionId, scope.orgId, scope.actorId].every((id) =>
        Types.ObjectId.isValid(id),
      )
    ) {
      return null;
    }
    const isAgent = scope.agentKey !== undefined && scope.agentKey.length > 0;
    const session = await ChatSession.findOne({
      _id: scope.sessionId,
      orgId: scope.orgId,
      isDeleted: false,
      ...(isAgent
        ? { agentKey: scope.agentKey, ...ONLY_AGENT }
        : EXCLUDE_AGENT),
    })
      .select(
        'userId isShared sharedWith title modelInfo agentKey metadata conversationErrors +harnessVersion',
      )
      .read('primary')
      .lean<
        ParticipantFields & {
          title?: string;
          modelInfo?: Json;
          agentKey?: string;
          harnessVersion?: string;
          conversationErrors?: ChatSessionDto['conversationErrors'];
        }
      >();
    if (session === null) return null;
    const messages = await ChatSessionMessage.find({
      sessionId: new Types.ObjectId(scope.sessionId),
      orgId: new Types.ObjectId(scope.orgId),
      ...NOT_REMOVED,
    })
      .select('+label +carriedThread')
      .sort({ seq: 1 })
      .populate({
        path: 'citations.citationId',
        model: 'citation',
        select: '-__v',
      })
      .read('primary')
      .lean<Json[]>();
    return {
      participants: sessionParticipantsOf(session),
      ...(takenOver(session) ? { takenOver: true as const } : {}),
      sessionType: isAgent ? 'agent' : 'chat',
      agentKey: isAgent ? (session.agentKey ?? null) : null,
      title: session.title ?? '',
      modelInfo: isObject(session.modelInfo) ? session.modelInfo : null,
      durable: session.harnessVersion === 'durable-v1',
      ...(await sourceMessages(
        scope.orgId,
        await withTheirOwners(messages, scope.orgId),
        // Read raw, it holds everyone's failures.
        session.conversationErrors,
      )),
    };
  }

  async commit(fork: ForkCommit, txHandle: Tx | ClientSession): Promise<void> {
    const marked = await AgentSessionForkModel.updateOne(
      { _id: forkRecordId(fork.key), result: null },
      { $set: { result: fork.result, completedAt: fork.now } },
      { session: asMongoSession(txHandle) },
    );
    if (marked.matchedCount === 0) throw new ForkAlreadyCommittedError();
    // The conversation through the repository, as on PostgreSQL, so its rows' change row is written in `tx` too.
    const tx = asMongoTx(txHandle);
    const repo = getConversationRepository();
    const orgId = fork.key.orgId;
    const owner = fork.key.actorId;
    const isAgent = fork.source.sessionType === 'agent';
    await repo.createSession(
      {
        id: fork.forkSessionId,
        orgId,
        userId: owner,
        initiator: owner,
        title: fork.source.title,
        lastActivityAt: fork.now,
        status: 'Complete',
        ...(isAgent
          ? {
              sessionType: 'agent' as const,
              ...(fork.source.agentKey !== null
                ? { agentKey: fork.source.agentKey }
                : {}),
              conversationSource: 'agent_chat' as const,
            }
          : { sessionType: 'chat' as const }),
        ...(fork.source.modelInfo !== null
          ? { modelInfo: fork.source.modelInfo }
          : {}),
        // An empty ledger: the next durable admission imports the copied messages (session-import.ts).
        ...(fork.source.durable
          ? {
              harnessVersion: 'durable-v1' as const,
              harnessLedger: EMPTY_LEDGER,
            }
          : {}),
        copyOf: fork.key.sourceSessionId,
      },
      tx,
    );
    const created = await repo.createCitations(
      fork.messages.flatMap((message) =>
        message.citations.map((citation) => citation.data as NewCitation),
      ),
      tx,
    );
    let next = 0;
    await repo.appendMessages(
      fork.forkSessionId,
      orgId,
      fork.messages.map(
        (message) =>
          ({
            messageType: message.messageType,
            content: message.content,
            ...copiedParts(message),
            ...message.fields,
            ...copiedAt(message.fields),
            citations: message.citations.map(({ data: _data, ...use }) => ({
              ...use,
              citationId: citationIdAt(created, next++),
            })),
            // Copied turns name no run: the original's runs are read only through the original (FORKFIX).
            ...(message.foreignTurn ? { foreignTurn: true } : { copied: true }),
          }) as unknown as NewMessage,
      ),
      tx,
      // Stored as copied, label and all; the fork's activity is when it was made, not when its turns were written.
      { sealed: true, keepActivity: true },
    );
  }
}
