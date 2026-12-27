import type { TFunction } from 'i18next';
import { toolDisplayName } from '../workspace/mcp-servers/tool-rules';
import type { ScheduleTool } from './interaction-wording';
import type { ApprovalStubStatus, MessagePart, ToolApprovalDecision, ToolApprovalDetails } from './types';
import { appLocale } from '@/lib/utils/app-locale';

const MAX_VALUE_CHARS = 300;
// How the app's answer to a card starts (Python `TOOL_APPROVAL_RESUME_PREFIX`).
const RESUME_PREFIX = 'Tool approval:';

/** The query that answers a card. It carries on the reply the card is in; it is never shown. */
export function toolApprovalResumeQuery(decision: ToolApprovalDecision): string {
  return `${RESUME_PREFIX} ${decision}`;
}

export function isToolApprovalResumeQuery(text: string | undefined | null): boolean {
  return typeof text === 'string' && text.trimStart().startsWith(RESUME_PREFIX);
}

/** A restricted card's hosts; one without its reached form is dropped, and one without a readable form reads as reached. */
function approvalHosts(value: unknown): Array<{ host: string; unicode: string }> {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item) => {
    if (!item || typeof item !== 'object') return [];
    const { host, unicode } = item as Record<string, unknown>;
    if (typeof host !== 'string' || !host) return [];
    return [{ host, unicode: typeof unicode === 'string' && unicode ? unicode : host }];
  });
}

/** The card's details from a wire frame or a saved part; anything not shaped like them is dropped. */
export function toolApprovalDetails(value: unknown): ToolApprovalDetails | null {
  if (!value || typeof value !== 'object') return null;
  const raw = value as Record<string, unknown>;
  const text = (key: string) => (typeof raw[key] === 'string' && raw[key] ? (raw[key] as string) : null);
  const approvalId = text('approvalId');
  const serverName = text('serverName');
  const toolName = text('toolName');
  if (!approvalId || !serverName || !toolName || typeof raw.expiresAt !== 'number') return null;
  const args = raw.arguments;
  return {
    approvalId,
    instanceId: text('instanceId') ?? '',
    serverName,
    toolName,
    toolTitle: text('toolTitle'),
    readOnly: raw.readOnly === true,
    kind: raw.kind === 'read' || raw.kind === 'write' || raw.kind === 'destructive' ? raw.kind : null,
    // Cards saved before it was sent were all MCP cards, which can.
    canRemember: raw.canRemember !== false,
    expiresAt: raw.expiresAt,
    arguments: args && typeof args === 'object' && !Array.isArray(args) ? (args as Record<string, unknown>) : null,
    ...(text('argumentsPreview') ? { argumentsPreview: text('argumentsPreview') as string } : {}),
    ...(text('source') ? { source: text('source') as string } : {}),
    ...(raw.schedule && typeof raw.schedule === 'object' && !Array.isArray(raw.schedule)
      ? { schedule: raw.schedule as Record<string, unknown> }
      : {}),
    // About this call's content, which no rule can approve ahead of time: never "Don't ask again".
    ...(raw.restricted === true ? { restricted: true, canRemember: false, hosts: approvalHosts(raw.hosts) } : {}),
  };
}

/** The call in this reply that is waiting for approval, at any depth (a sub-agent can ask too). */
export function findToolApproval(parts: MessagePart[] | undefined): ToolApprovalDetails | null {
  if (!parts) return null;
  let found: ToolApprovalDetails | null = null;
  for (const part of parts) {
    if (part.type === 'tool_call' && part.status === 'awaiting_approval') {
      found = toolApprovalDetails(part.approval) ?? found;
    } else if (part.type === 'sub_agent') {
      found = findToolApproval(part.parts) ?? found;
    }
  }
  return found;
}

/** Whether a reply ran a call that acts outside the chat, with a card or without: regenerating could run it again. */
export function hasApprovedCall(parts: MessagePart[] | undefined): boolean {
  return (parts ?? []).some((part) => (part.type === 'tool_call' && part.approved === true) || hasApprovedCall(part.parts));
}

/**
 * PipesHub's own `schedule_create` on classic chat (ADR-SCH-02 D5): its card says the schedule in words and asks
 * every time. Matched by the tool's owner as well as its name, so an MCP or toolset tool also called
 * `schedule_create` is never dressed as one.
 */
export function isScheduleCreateApproval(details: Pick<ToolApprovalDetails, 'source' | 'toolName'>): boolean {
  return scheduleToolOfApproval(details) === 'create';
}

const CLASSIC_SCHEDULE_TOOLS: ReadonlyMap<string, ScheduleTool> = new Map([
  ['schedule_create', 'create'],
  ['schedule_update', 'update'],
  ['schedule_delete', 'delete'],
]);

/** Which of PipesHub's schedule tools (ADR-SCH-03 D1) a classic card is for: only a `platform` tool can be one. */
export function scheduleToolOfApproval(details: Pick<ToolApprovalDetails, 'source' | 'toolName'>): ScheduleTool | null {
  return details.source === 'platform' ? (CLASSIC_SCHEDULE_TOOLS.get(details.toolName) ?? null) : null;
}

/** How a card names its tool: the server's title, else its name made readable. */
export function approvalToolLabel(details: Pick<ToolApprovalDetails, 'toolTitle' | 'toolName'>): string {
  return toolDisplayName(details.toolName, details.toolTitle);
}

// The built-in tools that can wait on a card, and what their cards hold where others hold a server's name, since these
// have none: the server's words for the tool, and on a card saved before it had any, its name or its label.
const BUILT_IN_TOOLS = new Map([
  ['dynamic__fetch_url', { key: 'chat.toolApproval.builtIn.openWebPage', noServer: ['Open a web page', 'dynamic__fetch_url'] }],
  ['run_code', { key: 'chat.toolApproval.builtIn.runCode', noServer: ['Run code', 'Ran code'] }],
  ['install_packages', { key: 'chat.toolApproval.builtIn.installPackages', noServer: ['Install code packages', 'Installed packages'] }],
]);

/** The words for a built-in tool, which has no server to name; none for a tool of an MCP server or a toolset. */
export function builtInToolKey(toolName: string | undefined, serverName?: string): string | undefined {
  const tool = BUILT_IN_TOOLS.get(toolName ?? '');
  return tool && (serverName === undefined || tool.noServer.includes(serverName)) ? tool.key : undefined;
}

export interface SettledToolApproval {
  key: string;
  tool: string;
  /** The words for a built-in tool, in place of `tool`. */
  toolKey?: string;
  /** Empty when the tool has none. */
  server: string;
  /**
   * `allowedNotRun`: allowed, but stopped before it ran (a Deny set since, or the tool is gone). `accessLost`: allowed,
   * and not run because the person no longer has access to the turn it was in.
   */
  answer: NonNullable<MessagePart['approvalAnswer']> | 'allowedNotRun' | 'accessLost';
  /** One of PipesHub's schedule tools: its receipt says the schedule, not the tool. */
  schedule?: ScheduleTool;
}

/** The cards this reply answered, in order, at any depth. */
export function settledToolApprovals(parts: MessagePart[] | undefined): SettledToolApproval[] {
  const settled: SettledToolApproval[] = [];
  const walk = (list: MessagePart[] | undefined) => {
    for (const part of list ?? []) {
      if (part.type === 'tool_call' && part.approvalAnswer) {
        const details = toolApprovalDetails(part.approval);
        const toolKey = details ? builtInToolKey(details.toolName, details.serverName) : builtInToolKey(part.toolName);
        const scheduleTool = details === null ? null : scheduleToolOfApproval(details);
        settled.push({
          key: part.toolCallId ?? String(settled.length),
          tool: details ? approvalToolLabel(details) : part.displayName || toolDisplayName(part.toolName ?? ''),
          ...(toolKey ? { toolKey } : {}),
          server: toolKey ? '' : details?.serverName ?? '',
          answer:
            part.approvalReason === 'access_lost'
              ? 'accessLost'
              : part.approvalAnswer === 'allowed' && part.status === 'blocked'
                ? 'allowedNotRun'
                : part.approvalAnswer,
          ...(scheduleTool !== null ? { schedule: scheduleTool } : {}),
        });
      }
      walk(part.parts);
    }
  };
  walk(parts);
  return settled;
}

const STUB_STATUSES: ReadonlySet<string> = new Set<ApprovalStubStatus>(['approved', 'not_run', 'denied', 'expired']);

/** Whether `status` is one a stub of someone else's card says once the card no longer waits. */
export const isApprovalStubStatus = (status: string | undefined): status is ApprovalStubStatus =>
  status !== undefined && STUB_STATUSES.has(status);

/**
 * How someone else's approval card stands once it no longer waits, from the stub the server's reader view gives in
 * its place: approved (it ran), approved but not run, declined, or expired. A card that still waits is
 * `findToolApproval`'s.
 */
export function findApprovalStub(
  parts: MessagePart[] | undefined,
): { status: ApprovalStubStatus; details: ToolApprovalDetails } | null {
  for (const part of parts ?? []) {
    if (part.type !== 'tool_call' || part.stub !== true || !isApprovalStubStatus(part.status)) continue;
    const details = toolApprovalDetails(part.approval);
    if (details) return { status: part.status, details };
  }
  return null;
}

/** Whether a reply waits on a card its person can still answer: there is no answer yet. */
export function waitsForApproval(parts: MessagePart[] | undefined, now: number = Date.now()): boolean {
  const card = findToolApproval(parts);
  return card !== null && card.expiresAt > now;
}

/** Whether a reply stopped on an approval card, or carries on from one: waiting, answered, or someone else's stub. */
export function hasApprovalCard(parts: MessagePart[] | undefined): boolean {
  return findToolApproval(parts) !== null || settledToolApprovals(parts).length > 0 || findApprovalStub(parts) !== null;
}

// The server's closing words for a turn that stopped on a card (Python `tool_approvals._WAITING`).
const WAITING_LINE = /\s*Waiting for your approval to run [^\n]*\.\s*$/;

// The same words as they were saved before the server had words for a built-in tool.
const NAMED_WAITING_LINE = /^(Waiting for your approval to run )(.+) on (.+)\.$/;

/** A waiting call's saved words, with a built-in tool in words. */
export function waitingWords(text: string, t: TFunction): string {
  const [, start, tool, server] = NAMED_WAITING_LINE.exec(text) ?? [];
  const key = builtInToolKey(tool, server ?? '');
  return key ? `${start}“${t(key)}”.` : text;
}

/** The answer without "Waiting for your approval to run …": the card says it. */
export function withoutWaitingLine(text: string): string {
  return text.replace(WAITING_LINE, '');
}

/** An answer's own words: none while its run waits on a card, and never the line that says it does. */
export function answerWords(pair: { answer: string; persistedParts?: MessagePart[] }): string {
  if (waitsForApproval(pair.persistedParts)) return '';
  return hasApprovalCard(pair.persistedParts) ? withoutWaitingLine(pair.answer) : pair.answer;
}

/** Whether a reply carries on from an answered approval card: the server won't regenerate it. */
export function answeredToolApproval(parts: MessagePart[] | undefined): boolean {
  return (parts ?? []).some(
    (part) => (part.type === 'tool_call' && Boolean(part.approvalAnswer)) || answeredToolApproval(part.parts)
  );
}

// Argument names that hold a point in time (`post_at`, `due_date`, `start_time`, `timestamp`, `ts`).
const TIME_ARG_NAME = /(^|[_\-.])(at|ts|time|timestamp|date|datetime)$|^(ts|timestamp)$|(At|Time|Timestamp|Date)$/;
// Unix seconds between 2001 and 2286, or the same range in milliseconds.
const EPOCH_SECONDS = { min: 1e9, max: 1e10 };
const EPOCH_MILLIS = { min: 1e12, max: 1e13 };

/** A Unix time (seconds or milliseconds) under a time-like argument name, as a local date and time. */
export function formatEpochArgument(name: string, value: unknown): string | null {
  if (!TIME_ARG_NAME.test(name)) return null;
  const n = typeof value === 'number' ? value : typeof value === 'string' && /^\d{9,13}(\.\d+)?$/.test(value.trim()) ? Number(value) : NaN;
  if (!Number.isFinite(n)) return null;
  const ms = n >= EPOCH_MILLIS.min && n < EPOCH_MILLIS.max ? n : n >= EPOCH_SECONDS.min && n < EPOCH_SECONDS.max ? n * 1000 : NaN;
  if (!Number.isFinite(ms)) return null;
  return new Date(ms).toLocaleString(appLocale(), { dateStyle: 'medium', timeStyle: 'short' });
}

// A list item that reads the same in a comma list: a person approving a write must see where each
// item ends and what type it is, so `['admins, owners']` and `['admins', 'owners']`, or `[1, true]`
// and `['1', 'true']`, cannot look alike.
function plainListItem(item: unknown): boolean {
  return typeof item === 'string' && item !== '' && !item.includes(',') && item.trim() === item;
}

function argumentText(name: string, value: unknown): string {
  if (typeof value === 'string') return formatEpochArgument(name, value) ?? value;
  if (typeof value === 'number') return formatEpochArgument(name, value) ?? String(value);
  if (Array.isArray(value) && value.length > 0 && value.every(plainListItem)) {
    return value.map((item) => String(item)).join(', ');
  }
  if (Array.isArray(value) && value.every((item) => item === null || typeof item !== 'object')) {
    return JSON.stringify(value);
  }
  if (value !== null && typeof value === 'object') return JSON.stringify(value, null, 2);
  return JSON.stringify(value) ?? String(value);
}

/** One line per argument, for a person to read before approving; long values are cut unless `full`.
 * Unix times under time-like names read as dates, lists of plain text as a comma list (as JSON when
 * the list is empty, holds numbers or booleans, or an item would blur into its neighbour), and nested values as indented JSON. */
export function approvalArgumentLines(
  args: Record<string, unknown>,
  { full = false }: { full?: boolean } = {}
): Array<{ name: string; value: string; cut: boolean }> {
  return Object.entries(args).map(([name, value]) => {
    const shown = argumentText(name, value);
    const cut = !full && shown.length > MAX_VALUE_CHARS;
    return { name, value: cut ? `${shown.slice(0, MAX_VALUE_CHARS)}…` : shown, cut };
  });
}
