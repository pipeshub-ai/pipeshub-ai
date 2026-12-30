/**
 * Row shapes of the conversation tables and the pure conversions between them and the DTOs the repository returns.
 * The DTOs are the ones the document store served (same key set, same JSON types); a column that is NULL is an
 * omitted key unless the row lists its field in `nulls` (a field stored as an explicit null).
 */
import {
  shapeAppliedFilters,
  shapeCitationRef,
  shapeFeedback,
  shapeFollowUp,
  shapeMessageMetadata,
  shapeReasoning,
  shapeReference,
  shapeTool,
  shapeAttachment,
  shapeHarnessFields,
} from './pg-schema';
import {
  asOfItsOwner,
  HANDED_OVER,
  ownersFailures,
  stripHandOvers,
  type HandedChat,
} from './chat-files';
import { asItsWriters } from './hand-overs/turn-writer';
import { clean } from './stored-shapes';

/** Also exported here, beside the row conversions, for callers that import it from this module. */
export { storedCitationMetadata } from './stored-shapes';
import { sanitizeUnavailableTools } from '../../../modules/enterprise_search/utils/unavailable-tools';
import type {
  ChatSessionDto,
  CitationDto,
  MessageDto,
  MessageRow,
  NewMessage,
  SessionErrorDto,
} from './types';

export interface SessionRow {
  id: string;
  org_id?: string;
  session_type: 'chat' | 'agent';
  user_id: string;
  initiator: string;
  title: string | null;
  is_shared: boolean;
  share_link: string | null;
  is_deleted: boolean;
  deleted_by: string | null;
  is_archived: boolean;
  archived_by: string | null;
  last_activity_at: Date | null;
  status: string | null;
  fail_reason: string | null;
  next_seq?: number;
  model_info: Record<string, unknown>;
  conversation_errors: Array<Record<string, unknown>>;
  metadata: Record<string, unknown> | null;
  agent_key: string | null;
  conversation_source: string | null;
  compacted_summary: string | null;
  compacted_at_turn_index: number | null;
  compacted_at_timestamp: string | null;
  project_id: string | null;
  project_visibility: string | null;
  version: number;
  nulls: string[];
  is_pinned: boolean;
  rev: number;
  is_temporary: boolean;
  expires_at: Date | null;
  created_at: Date;
  updated_at: Date;
  shared_with: Array<{ userId: string; accessLevel: 'read' | 'write' }>;
}

export interface MessageSqlRow {
  id: string;
  session_id: string;
  seq: number;
  message_type: MessageDto['messageType'];
  content: string;
  content_format: string | null;
  status: string | null;
  confidence: string | null;
  citations: Array<Record<string, unknown>>;
  follow_up_questions: unknown[];
  feedback: unknown[];
  metadata: Record<string, unknown> | null;
  model_info: Record<string, unknown> | null;
  applied_filters: Record<string, unknown> | null;
  attachments: unknown[];
  reference_data: unknown[];
  tools: unknown[];
  reasoning: unknown[];
  parts: unknown[];
  unavailable_tools: unknown[];
  /** The version of the stored content; its label columns are never selected with it. */
  label_ver: string | null;
  created_at: Date;
  updated_at: Date;
  sender_id?: string | null;
  harness?: Record<string, unknown> | null;
  author_user_id?: string | null;
  requested_by?: string | null;
  in_reply_to?: string | null;
  change_rev?: number | null;
  consent?: unknown;
  /** Only when the read asked for labels. */
  label?: unknown;
  /** The row's chat, when it was handed over (`asOfItsOwner`). */
  handed?: HandedChat | null;
  /** Whose the row is by its turn's question, when it names no one (`TURN_WRITER`). */
  turn_writer?: string | null;
}

export interface CitationSqlRow {
  id: string;
  content: string;
  chunk_index: number;
  citation_type: string;
  metadata: Record<string, unknown>;
  version: number;
  created_at: Date;
  updated_at: Date;
}

const put = (o: Record<string, unknown>, k: string, v: unknown): void => {
  if (v !== null && v !== undefined) o[k] = v;
};

const asMap = (
  o: Record<string, unknown> | null | undefined,
): Map<string, unknown> | undefined =>
  o ? new Map(Object.entries(o)) : undefined;

interface SessionShape {
  /** A document read (`toObject()`): maps stay maps, `__v` is present. A lean read has plain objects. */
  doc: boolean;
  /** Reads that selected `-__v` leave it out. */
  version: boolean;
  /** Only a freshly created session carries its internal fields. */
  withInternals?: boolean;
  /** Shared-with-me lists drop the member list. */
  omitSharedWith?: boolean;
}

function sessionErrors(
  list: Array<Record<string, unknown>>,
  doc: boolean,
): SessionErrorDto[] {
  return list.map((e) => {
    const out: Record<string, unknown> = { message: e.message };
    put(out, '_id', e._id);
    put(out, 'errorType', e.errorType);
    out.timestamp = new Date(String(e.timestamp));
    put(out, 'messageId', e.messageId);
    put(out, 'stack', e.stack);
    put(out, 'requestedBy', e.requestedBy);
    if (e.metadata)
      out.metadata = doc
        ? asMap(e.metadata as Record<string, unknown>)
        : e.metadata;
    return out as unknown as SessionErrorDto;
  });
}

export function sessionDto(
  r: SessionRow,
  orgId: string,
  s: SessionShape,
): ChatSessionDto {
  // Of a chat that was handed over, only its owner's own failures (`withoutHandOvers`).
  const failures = r.metadata?.[HANDED_OVER]
    ? ownersFailures(r.user_id, r.conversation_errors, r.fail_reason)
    : { errors: r.conversation_errors, failReason: r.fail_reason };
  const o: Record<string, unknown> = {
    _id: r.id,
    orgId,
    userId: r.user_id,
    initiator: r.initiator,
    isShared: r.is_shared,
    isDeleted: r.is_deleted,
    isArchived: r.is_archived,
    modelInfo: r.model_info,
    conversationErrors: sessionErrors(failures.errors, s.doc),
  };
  put(o, 'title', r.title);
  put(o, 'shareLink', r.share_link);
  if (!s.omitSharedWith) o.sharedWith = r.shared_with;
  // A pin belongs to its owner, so a list of chats shared with the reader never shows it.
  if (r.is_pinned && !s.omitSharedWith) o.isPinned = true;
  if (r.is_temporary) o.isTemporary = true;
  put(o, 'expiresAt', r.expires_at);
  put(o, 'deletedBy', r.deleted_by);
  if (r.archived_by !== null) o.archivedBy = r.archived_by;
  else if (r.nulls.includes('archived_by')) o.archivedBy = null;
  if (r.last_activity_at) o.lastActivityAt = r.last_activity_at.getTime();
  put(o, 'status', r.status);
  put(o, 'failReason', failures.failReason);
  if (r.metadata) o.metadata = s.doc ? asMap(r.metadata) : r.metadata;
  put(o, 'agentKey', r.agent_key);
  put(o, 'conversationSource', r.conversation_source);
  put(o, 'compactedSummary', r.compacted_summary);
  put(o, 'compactedAtTurnIndex', r.compacted_at_turn_index);
  if (r.compacted_at_timestamp !== null)
    o.compactedAtTimestamp = Number(r.compacted_at_timestamp);
  put(o, 'projectId', r.project_id);
  put(o, 'projectVisibility', r.project_visibility);
  // The change counter readers holding a copy compare, as the document store returns it.
  o.rev = r.rev;
  o.createdAt = r.created_at;
  o.updatedAt = r.updated_at;
  if (s.version) o.__v = r.version;
  if (s.withInternals) {
    o.sessionType = r.session_type;
    o.nextSeq = r.next_seq ?? 0;
  }
  return stripHandOvers(o) as unknown as ChatSessionDto;
}

/** The fields a new session is created with, as the document store would have stored them. */
export const MODEL_FIELDS = [
  'modelKey',
  'modelName',
  'modelProvider',
  'chatMode',
  'modelFriendlyName',
  'reasoningEffort',
] as const;

/** An answer also keeps the note the AI service added about the model that wrote it. */
export const MESSAGE_MODEL_FIELDS = [...MODEL_FIELDS, 'modelNote'] as const;

export function storedModelInfo(
  m: Record<string, unknown> | undefined,
  fields: readonly string[] = MODEL_FIELDS,
): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const f of fields)
    if (m?.[f] !== undefined && m[f] !== null) out[f] = m[f];
  out.chatMode ??= 'quick';
  return out;
}

/** A feedback entry as the document schema stored it: unknown fields dropped, defaults filled. */
export const storedFeedback = (
  f: Record<string, unknown>,
): Record<string, unknown> => clean(shapeFeedback(f));

export interface StoredMessage {
  citations: unknown[];
  followUpQuestions: unknown[];
  feedback: unknown[];
  metadata: Record<string, unknown> | null;
  modelInfo: Record<string, unknown>;
  /** Null when the message carried no scope: the document store keeps the field absent then. */
  appliedFilters: Record<string, unknown> | null;
  attachments: unknown[];
  referenceData: unknown[];
  tools: unknown[];
  reasoning: unknown[];
  parts: unknown[];
  unavailableTools: unknown[];
  senderId: string | null;
  label: unknown;
  harness: Record<string, unknown> | null;
}

const each = (
  v: readonly unknown[] | undefined,
  shape: (x: unknown) => unknown,
): unknown[] => (v ?? []).map(shape).map((x) => clean(x));

/** Attachment refs as the document schema stored them. */
export const storedAttachments = (
  attachments: readonly unknown[] | undefined,
): unknown[] => each(attachments, shapeAttachment);

/** Message fields as the document schema stored them (unknown fields dropped, defaults filled), as the columns hold them. */
export function storedMessage(m: NewMessage): StoredMessage {
  const referenceData = each(m.referenceData, shapeReference);
  const tools = each(m.tools, shapeTool);
  const reasoning = each(m.reasoning, shapeReasoning);
  const parts = clean(m.parts ?? []);
  return {
    citations: each(m.citations, shapeCitationRef),
    followUpQuestions: each(m.followUpQuestions, shapeFollowUp),
    feedback: each(m.feedback, shapeFeedback),
    metadata: clean(shapeMessageMetadata(m.metadata)),
    modelInfo: storedModelInfo(
      m.modelInfo as unknown as Record<string, unknown> | undefined,
      MESSAGE_MODEL_FIELDS,
    ),
    appliedFilters:
      m.appliedFilters == null
        ? null
        : clean(shapeAppliedFilters(m.appliedFilters)),
    attachments: each(m.attachments, shapeAttachment),
    referenceData,
    tools,
    reasoning,
    parts,
    unavailableTools: sanitizeUnavailableTools(m.unavailableTools),
    senderId: m.senderId != null ? String(m.senderId) : null,
    label: m.label != null ? clean(m.label) : null,
    harness: clean(shapeHarnessFields(m)),
  };
}

export function messageDto(
  r: MessageSqlRow,
  orgId: string,
  citationDocs?: Map<string, CitationDto | undefined>,
  withSender = false,
): MessageRow {
  const o: Record<string, unknown> = {
    _id: r.id,
    sessionId: r.session_id,
    orgId,
    seq: r.seq,
    messageType: r.message_type,
    content: r.content,
    citations: r.citations.map((c) => {
      if (!citationDocs) return c;
      const doc = citationDocs.get(String(c.citationId));
      return { ...c, citationId: doc ?? null };
    }),
    followUpQuestions: r.follow_up_questions,
    feedback: r.feedback,
    modelInfo: r.model_info,
    attachments: r.attachments,
    createdAt: r.created_at,
    updatedAt: r.updated_at,
  };
  put(o, 'appliedFilters', r.applied_filters);
  put(o, 'contentFormat', r.content_format);
  put(o, 'status', r.status);
  put(o, 'confidence', r.confidence);
  put(o, 'metadata', r.metadata);
  o.referenceData = r.reference_data;
  o.tools = r.tools;
  o.reasoning = r.reasoning;
  o.parts = r.parts;
  // Absent when none, as the document schema kept it.
  if (r.unavailable_tools.length) o.unavailableTools = r.unavailable_tools;
  put(o, 'senderId', r.sender_id);
  if (r.harness) Object.assign(o, r.harness);
  // Who put the files there stays in the store.
  delete o.filesPutBy;
  // Read as a label is: only by who asks for the labels.
  if (r.label === undefined) delete o.carriedThread;
  put(o, 'label', r.label);
  // The answer's provenance and its label history stay in their columns: a row read back never carries them.
  put(o, 'labelVer', r.label_ver);
  put(o, 'authorUserId', r.author_user_id);
  put(o, 'requestedBy', r.requested_by);
  put(o, 'inReplyTo', r.in_reply_to);
  put(o, 'changeRev', r.change_rev);
  // An answer's share, as the document store returns it; whom it covers and who asked stay on the server.
  put(o, 'consent', r.consent);
  return {
    dto: asOfItsOwner(
      asItsWriters(o, r.turn_writer, withSender),
      r.handed ?? undefined,
      withSender,
    ) as unknown as MessageDto,
  };
}

export function citationDto(
  r: CitationSqlRow,
  withVersion: boolean,
): CitationDto {
  const o: Record<string, unknown> = {
    _id: r.id,
    content: r.content,
    chunkIndex: r.chunk_index,
    citationType: r.citation_type,
    metadata: r.metadata,
    createdAt: r.created_at,
    updatedAt: r.updated_at,
  };
  if (withVersion) o.__v = r.version;
  return o as unknown as CitationDto;
}
