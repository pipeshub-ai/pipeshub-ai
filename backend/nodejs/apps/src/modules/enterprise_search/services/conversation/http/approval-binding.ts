import { BadRequestError } from '../../../../../libs/errors/http.errors';
import { getConversationRepository } from '../../../../../libs/repositories/conversation';
import {
  ApprovalCardClosedError,
  ApprovalNotAllowedError,
} from '../domain/errors';
import { ReaderRow, idOf, rowAuthorOf } from '../privacy/visibility';

/** The body field the app sends to answer an approval card (Python `ToolApprovalAnswer`). */
export interface ToolApprovalAnswer {
  approvalId: string;
  decision: 'allow' | 'deny';
  remember?: boolean;
  /**
   * The row that held the card, which only `bindApproval` sets (the request schema never takes it from the caller):
   * the AI backend runs the call only while the history it is sent still gives the model that row.
   */
  cardRowId?: string;
}

export interface ApprovalBody {
  query?: unknown;
  resume?: unknown;
  mentions?: unknown;
  replyTo?: unknown;
  attachments?: unknown;
  addPrincipals?: unknown;
  toolApproval?: ToolApprovalAnswer;
}

/** The card an answer is bound to: the reply row that holds it, its call, and the guest agent whose run asked, if any. */
export interface BoundApproval {
  cardRowId: string;
  toolCallId?: string;
  agentKey?: string;
  /** What the card said it would run, where it named a connection. */
  card?: { instanceId: string; source: unknown; readOnly: boolean };
}

/** The chat an answer is sent in, and who sends it. `ownerId` authors rows that name no author. */
export interface ApprovalScope {
  readonly sessionId: { toString(): string };
  readonly orgId: { toString(): string };
  readonly callerId: string;
  readonly ownerId: string;
}

/** Why an answer binds to no card: none in reach, another person's, answered, passed by, or expired. */
export type ApprovalRefusal =
  'not_found' | 'not_yours' | 'answered' | 'closed' | 'expired';

/** The error an answer that binds to no card is refused with; a caller can word or code it its own way. */
export type RefuseApproval = (reason: ApprovalRefusal) => Error;

/** The text the app sends with the answer (`toolApprovalResumeQuery`); the AI backend resumes only on it. */
export const approvalAnswerText = (decision: string): string =>
  `Tool approval: ${decision}`;

// The stored answer's text, whatever the decision (Python `TOOL_APPROVAL_RESUME_PREFIX`).
const ANSWER_PREFIX = 'Tool approval:';

const isApprovalAnswerText = (content: unknown): boolean =>
  typeof content === 'string' && content.trimStart().startsWith(ANSWER_PREFIX);

// A sub-agent's card sits in the parts of the sub-agent's own part.
const MAX_PART_DEPTH = 4;
// Rows read at a time, newest first, looking back for a card.
const PAGE_ROWS = 100;
// How far back an answer looks for its card, so a made-up or stale id reads a bounded part of a long chat. A card
// stays open 60 minutes (Python `APPROVAL_TTL_SECONDS`), far less than a chat takes to write this many rows.
const LOOK_BACK_ROWS = 4_000;

const REFUSALS: Readonly<Record<ApprovalRefusal, string>> = {
  not_found: "There's no such approval request in this chat, so nothing ran",
  not_yours:
    'Only the person whose question asked for this approval can answer it, so nothing ran',
  answered: 'This approval request was already answered, so nothing ran',
  closed: 'This approval request is no longer open, so nothing ran',
  expired:
    'This approval request expired, so nothing ran. Ask again to run it.',
};

/** The words a refusal is told in, for a caller that raises its own error. */
export const approvalRefusalMessage = (reason: ApprovalRefusal): string =>
  REFUSALS[reason];

/** The default refusal: 403 for another person's card, 409 (with its reason) for one that is not open. */
export const refuseApproval: RefuseApproval = (reason) =>
  reason === 'not_yours'
    ? new ApprovalNotAllowedError(REFUSALS[reason])
    : new ApprovalCardClosedError(REFUSALS[reason], reason);

// What the AI backend answers with when a run ends with nothing to say: no reply to the card.
const EMPTY_ANSWER_FALLBACK =
  "I wasn't able to generate a response. Please try rephrasing.";

/**
 * Whether `reply`, the person's next reply after their card answer, shows the run that took the answer finished. One
 * that was stopped or failed did not, nor one that left no reply or came back with nothing to say: the person can send
 * the answer again, as the app and the AI backend both hold.
 */
export const tookTheAnswer = (
  reply:
    { messageType?: unknown; status?: unknown; content?: unknown } | undefined,
): boolean => {
  if (!reply || reply.messageType === 'error' || reply.status === 'stopped') {
    return false;
  }
  const text = typeof reply.content === 'string' ? reply.content.trim() : '';
  return text !== '' && text !== EMPTY_ANSWER_FALLBACK;
};

interface ApprovalPart {
  type?: unknown;
  toolCallId?: unknown;
  status?: unknown;
  approvalAnswer?: unknown;
  approved?: unknown;
  approval?: {
    approvalId?: unknown;
    expiresAt?: unknown;
    instanceId?: unknown;
    source?: unknown;
    readOnly?: unknown;
  };
  parts?: unknown;
}

/** The first tool call in a reply's parts that `match` takes, at every depth a sub-agent can ask from. */
function findCall(
  parts: unknown,
  match: (part: ApprovalPart) => boolean,
  depth = 0,
): ApprovalPart | undefined {
  if (!Array.isArray(parts) || depth >= MAX_PART_DEPTH) return undefined;
  for (const item of parts as unknown[]) {
    if (item === null || typeof item !== 'object') continue;
    const part = item as ApprovalPart;
    if (part.type === 'tool_call' && match(part)) return part;
    const nested = findCall(part.parts, match, depth + 1);
    if (nested) return nested;
  }
  return undefined;
}

/**
 * Whether `reply` shows its answer settled the card's call: the AI backend shows a settled call on the answer's reply
 * with how it was answered (`approvalAnswer`). A reply that settled nothing, as when the answer couldn't be claimed,
 * leaves the card open: sent again, the AI backend still runs the call at most once.
 */
const settledCall = (reply: ReaderRow, toolCallId: unknown): boolean =>
  typeof toolCallId === 'string' &&
  findCall(
    reply.parts,
    (part) =>
      part.toolCallId === toolCallId && typeof part.approvalAnswer === 'string',
  ) !== undefined;

const isWaiting = (part: ApprovalPart): boolean =>
  part.status === 'awaiting_approval' &&
  typeof part.approvalAnswer !== 'string';

// A card without its expiry can't be shown to be open.
const hasExpired = (part: ApprovalPart, now: number): boolean => {
  const expiresAt = part.approval?.expiresAt;
  return typeof expiresAt !== 'number' || expiresAt <= now;
};

interface LookBack {
  /** The newest reply holding the card, and the card in it; none when no reply within reach holds it. */
  card?: { row: ReaderRow; part: ApprovalPart };
  /**
   * What the caller wrote after the card that closes it: a question, or an answer whose run finished and settled the
   * card's call. Any other answer leaves it open (sent again, the AI backend runs the call at most once), and other
   * people's rows never close it.
   */
  closedBy?: 'asked' | 'answered';
}

/** Reads the chat back from its newest row to the reply holding the card with `approvalId`, whoever asked for it. */
async function lookBack(
  scope: ApprovalScope,
  approvalId: string,
): Promise<LookBack> {
  const repo = getConversationRepository();
  const sessionId = scope.sessionId.toString();
  const orgId = scope.orgId.toString();
  let asked = false;
  // The caller's next reply after the row being read: the one that took an answer of theirs.
  let nextReply: ReaderRow | undefined;
  // Those replies to the caller's answers, newest first, until a question of theirs.
  const answerReplies: ReaderRow[] = [];
  let maxSeq: number | undefined;
  for (let read = 0; read < LOOK_BACK_ROWS; read += PAGE_ROWS) {
    const page = await repo.listMessages(sessionId, {
      orgId,
      order: 'desc',
      limit: PAGE_ROWS,
      ...(maxSeq !== undefined && { maxSeq }),
    });
    for (const { dto } of page) {
      const row = dto as unknown as ReaderRow;
      if (row.removedAt != null) continue;
      if (row.messageType === 'bot_response') {
        const part = findCall(
          row.parts,
          (call) => call.approval?.approvalId === approvalId,
        );
        if (part) {
          const answered = answerReplies.some((reply) =>
            settledCall(reply, part.toolCallId),
          );
          return {
            card: { row, part },
            closedBy: answered ? 'answered' : asked ? 'asked' : undefined,
          };
        }
      }
      if (rowAuthorOf(row, scope.ownerId) !== scope.callerId) continue;
      if (row.messageType === 'bot_response' || row.messageType === 'error') {
        nextReply = row;
      } else if (row.messageType === 'user_query' && !asked) {
        if (!isApprovalAnswerText(dto.content)) asked = true;
        else if (nextReply && tookTheAnswer(nextReply))
          answerReplies.push(nextReply);
      }
    }
    const oldest = page[page.length - 1];
    if (oldest === undefined || page.length < PAGE_ROWS) break;
    maxSeq = oldest.dto.seq - 1;
  }
  return {};
}

const isEmpty = (value: unknown): boolean =>
  value === undefined || (Array.isArray(value) && value.length === 0);

/** The app's answer and nothing else: its text, and nothing that would store, notify or add anything with it. */
const onlyTheAnswer = (body: ApprovalBody, text: string): boolean =>
  typeof body.query === 'string' &&
  body.query.trim() === text &&
  body.resume === undefined &&
  body.replyTo === undefined &&
  isEmpty(body.attachments) &&
  isEmpty(body.addPrincipals);

/**
 * Only the person whose run raised an approval card answers it: an answer is bound to an open card of the sender's own
 * run in this chat, or refused before the run and any AI call, so nothing runs. The body is the app's answer and
 * nothing else (`onlyTheAnswer`). Returns undefined when the body answers no approval card.
 */
export async function assertApprovalAllowed(
  scope: ApprovalScope,
  body: ApprovalBody,
  now: number = Date.now(),
  refuse: RefuseApproval = refuseApproval,
): Promise<BoundApproval | undefined> {
  const answer = body.toolApproval;
  if (answer === undefined) return undefined;
  const text = approvalAnswerText(answer.decision);
  if (!onlyTheAnswer(body, text)) {
    throw new BadRequestError(
      `An answer to an approval request carries only the text "${text}"`,
    );
  }
  const { card, closedBy } = await lookBack(scope, answer.approvalId);
  if (card === undefined) throw refuse('not_found');
  if (rowAuthorOf(card.row, scope.ownerId) !== scope.callerId) {
    throw refuse('not_yours');
  }
  if (closedBy === 'answered' || !isWaiting(card.part)) {
    throw refuse('answered');
  }
  if (closedBy === 'asked') throw refuse('closed');
  if (hasExpired(card.part, now)) throw refuse('expired');
  const id = idOf(card.row._id);
  // A row read back always has its id; one without cannot be named to the AI backend, so the answer is refused.
  if (id === undefined) throw refuse('not_found');
  const agentKey = card.row.respondingAgentKey;
  const toolCallId = card.part.toolCallId;
  const { instanceId, source, readOnly } = card.part.approval ?? {};
  return {
    cardRowId: id,
    ...(typeof instanceId === 'string' && {
      card: { instanceId, source, readOnly: readOnly !== false },
    }),
    ...(typeof toolCallId === 'string' && { toolCallId }),
    ...(typeof agentKey === 'string' && { agentKey }),
  };
}

const boundApprovals = new WeakMap<object, BoundApproval>();

/**
 * Makes an answer the request the AI backend resumes on: the app's text for the decision, no mentions, so it notifies
 * nobody and the chat stores nothing of the card's own words, and the row the card is on, found here, never one the
 * app names.
 */
export function bindApproval(
  req: { body?: unknown },
  bound: BoundApproval,
): void {
  const body = req.body as ApprovalBody;
  if (body.toolApproval !== undefined) {
    body.query = approvalAnswerText(body.toolApproval.decision);
    body.toolApproval = { ...body.toolApproval, cardRowId: bound.cardRowId };
  }
  delete body.mentions;
  boundApprovals.set(req, bound);
}

/** The card `bindApproval` bound this request to. */
export const boundApprovalOf = (req: object): BoundApproval | undefined =>
  boundApprovals.get(req);
