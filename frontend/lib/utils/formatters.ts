import { appLocale } from './app-locale';
import { localDaysBetween } from './local-day';

/**
 * Format file size in bytes to human readable format
 */
export function formatSize(bytes?: number): string {
  if (!bytes) return '—';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/**
 * Format date string to localized format (e.g., "3 Nov 2025")
 */
export function formatDate(dateString: string | number): string {
  const date = new Date(dateString);
  const locale = appLocale();
  if (locale && !locale.startsWith('en')) {
    return date.toLocaleDateString(locale, { day: 'numeric', month: 'short', year: 'numeric' });
  }
  const day = date.getDate();
  const month = date.toLocaleDateString('en-US', { month: 'short' });
  const year = date.getFullYear();
  return `${day} ${month} ${year}`;
}

export function formatDateTime(dateString: string | number): string {
  const date = new Date(dateString);
  const time = date.toLocaleTimeString(appLocale(), {
    hour: 'numeric',
    minute: '2-digit',
  });
  return `${formatDate(dateString)}, ${time}`;
}

/**
 * Format a conversation's date for display as a subtitle in the chat search view.
 *
 * Logic:
 *  - If updatedAt is more than a month after createdAt, the conversation
 *    was actively used later → show updatedAt month.
 *  - Otherwise show createdAt month.
 *
 * Result format: "Month Year"  (e.g. "October 2025")
 */
export function formatConversationDateForSearch(createdAt: string, updatedAt: string): string {
  const created = new Date(createdAt);
  const updated = new Date(updatedAt);

  // Difference in months (can be fractional; >1 = more than one calendar month apart)
  const monthsDiff =
    (updated.getFullYear() - created.getFullYear()) * 12 +
    (updated.getMonth() - created.getMonth());

  const target = monthsDiff > 1 ? updated : created;
  return target.toLocaleDateString(appLocale() ?? 'en-US', { month: 'long', year: 'numeric' });
}

// Code, as the page reads it. A block: its fence starts a line (after the indent or `>` it stands at), and the same fence
// alone on a line ends it, else the end of the quote it is in, or of the text. Or a span: between as many backticks, on
// one line. A number in it is an index, never a citation, and a star is code.
const CODE =
  /^(?=[ \t]*(>)?)([ \t>]*)((`|~)\4{2,})(?!(?<=`)[^\n]*`)[^\n]*(?:\n(?=[ \t]*\1)(?![ \t>]*\3\4*[ \t]*$)[^\n]*)*(?:\n(?=[ \t]*\1)[ \t>]*\3\4*[ \t]*$)?|(?<!`)(`+)(?!`)([^\n]*?[^`\n])\5(?!`)/gm;

/** What `CODE` finds: the text of a block or span, then a block's indent and fence, or a span's backticks and words. */
type Code = [text: string, indent?: string, fence?: string, ticks?: string, span?: string];

/** `text` with `change` made to the words outside its code; `code` says what becomes of a block or span (itself). */
export function outsideCode(text: string, change: (words: string) => string, code = (...[block]: Code): string => block): string {
  const held: string[] = [];
  const words = text.replace(
    CODE,
    (block, _quote, indent, fence, _sign, ticks, span) => `\u0001${held.push(code(block, indent, fence, ticks, span)) - 1}\u0001`,
  );
  return change(words).replace(/\u0001(\d+)\u0001/g, (_place, i: string) => held[Number(i)]);
}

/** Code as the page shows it: a span without its backticks, a block without its fences and the indent they stand at. */
function codeText(...[block, indent = '', fence, ticks = '', span = '']: Code): string {
  if (fence === undefined) return ticks.length > 1 ? span.trim() : span;
  const lines = block.split('\n').slice(1);
  const last = lines.at(-1)?.replace(/[ \t\r>]/g, '') ?? '';
  if (last.startsWith(fence) && last === fence[0].repeat(last.length)) lines.pop();
  return lines
    .map((line) => (line.startsWith(indent) ? line.slice(indent.length) : line))
    .join('\n')
    .trimEnd();
}

/**
 * Strip citation markers like [1], [2] etc. and remove markdown formatting; code keeps its text as it is.
 * `isCitation` says which numbers are citations: without it, every one outside code.
 * Returns plain text suitable for clipboard copy.
 */
export function stripMarkdownAndCitations(text: string, isCitation: (n: number) => boolean = () => true): string {
  const strip = (words: string) =>
    words
      // Remove citation markers e.g. [1], [2], with the link a stored answer gives them
      .replace(/\s*\[{1,2}(\d+)\]{1,2}(?:\((?:[^()\n]|\([^()\n]*\))*\))?/g, (marker, n: string) =>
        isCitation(Number(n)) ? '' : marker,
      )
      // Remove heading markers
      .replace(/^#{1,6}\s+/gm, '')
      // Remove bold/italic markers, one inside the other too; a star with a space beside it is a sum's
      .replace(/(\*{1,3})(?=\S)(.*?\S)\1/g, '$2')
      .replace(/(\*{1,2})(?=\S)(.*?\S)\1/g, '$2')
      // Remove links, keep text
      .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
      // Remove horizontal rules
      .replace(/^---+$/gm, '')
      // Collapse multiple newlines
      .replace(/\n{3,}/g, '\n\n')
      .trim();
  return outsideCode(text, strip, codeText);
}

/**
 * Turn snake_case identifiers into title-style labels (e.g. shared_drive → Shared Drive).
 */
export function formatSnakeCaseTitle(value: string): string {
  if (!value) return '';
  return value
    .split('_')
    .filter(Boolean)
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(' ');
}

/**
 * Format chatMode for display label (capitalize first letter).
 * Handles API form `agent:<strategy>` from agent streams.
 */
export function formatChatMode(chatMode?: string): string {
  if (!chatMode) return '';
  if (chatMode.startsWith('agent:')) {
    const strategy = chatMode.slice('agent:'.length);
    // API uses `planExecute` (legacy alias: `verification`); UI label reads as "Plan & Execute"
    const label =
      strategy === 'planExecute' || strategy === 'verification'
        ? 'Plan & Execute'
        : strategy.length > 0
          ? strategy.charAt(0).toUpperCase() + strategy.slice(1)
          : strategy;
    return `Agent (${label})`;
  }
  const words = chatMode.split('_').filter(Boolean).join(' ').toLowerCase();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

interface ToolActivityPart {
  type?: string;
  toolName?: string;
  status?: string;
  parts?: ToolActivityPart[];
}

export type AnswerSearchSource = 'internal' | 'web' | 'internal_and_web';

// Tool names come as `<toolset>.<tool>` or `<toolset>_<tool>`; these are the
// toolsets the Internal search / Web search toggles turn on and off.
const INTERNAL_SEARCH_TOOL = /^(retrieval|knowledgehub|knowledge_hub|knowledgegraph|knowledge_graph)([._]|$)/i;
const WEB_SEARCH_TOOL = /(^|[._])(web_search|fetch_url)$/i;
// A call refused by policy, still waiting on approval, or that failed fed nothing into the answer.
const UNUSED_TOOL_STATUSES = new Set(['blocked', 'awaiting_approval', 'failed']);

/**
 * Which search an assistant answer actually used, read from its tool calls.
 * Null when it used neither (or the message carries no activity).
 */
export function answerSearchSource(parts?: ToolActivityPart[] | null): AnswerSearchSource | null {
  let internal = false;
  let web = false;
  const visit = (list: ToolActivityPart[] | undefined) => {
    for (const part of list ?? []) {
      if (part.type === 'tool_call' && part.toolName && !UNUSED_TOOL_STATUSES.has(part.status ?? '')) {
        if (INTERNAL_SEARCH_TOOL.test(part.toolName)) internal = true;
        else if (WEB_SEARCH_TOOL.test(part.toolName)) web = true;
      }
      if (part.parts?.length) visit(part.parts);
    }
  };
  visit(parts ?? undefined);
  if (internal && web) return 'internal_and_web';
  if (internal) return 'internal';
  if (web) return 'web';
  return null;
}

/**
 * Format a Unix timestamp (ms) as a relative time string.
 * e.g. "Just now", "3 minutes ago", "2 hours ago", "5 days ago", "3 Nov 2025"
 */
export function formatRelativeTime(timestamp?: number | null): string {
  if (!timestamp) return '—';
  const now = Date.now();
  const diff = now - timestamp;
  const seconds = Math.floor(diff / 1000);
  const minutes = Math.floor(diff / 60000);
  const hours = Math.floor(diff / 3600000);

  const rtf = new Intl.RelativeTimeFormat(appLocale(), { numeric: 'auto' });

  if (seconds < 60) return rtf.format(-seconds, 'second');
  if (minutes < 60) return rtf.format(-minutes, 'minute');
  if (hours < 24) return rtf.format(-hours, 'hour');

  // Past a day, count the viewer's calendar days: 11 PM two days back is "2 days ago", not "yesterday".
  const days = Math.max(1, localDaysBetween(timestamp, now));
  if (days < 7) return rtf.format(-days, 'day');

  const weeks = Math.floor(days / 7);
  if (weeks < 4) return rtf.format(-weeks, 'week');

  const date = new Date(timestamp);
  return date.toLocaleDateString(appLocale(), {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
  });
}

/**
 * Format a Unix timestamp (ms) as a short month+day string.
 * e.g. "Nov 3"
 */
export function formatEnabledDate(timestamp?: number): string {
  if (!timestamp) return '';
  const date = new Date(timestamp);
  return date.toLocaleDateString(appLocale(), {
    month: 'short',
    day: 'numeric',
  });
}

/*
 * Converts a raw name to a slug suitable for icon filenames.
 * Lowercases everything and replaces spaces / special characters with hyphens.
 *
 * Examples:
 *   toIconSlug('openAI')        → 'openai'
 *   toIconSlug('Google Gemini') → 'google-gemini'
 *   toIconSlug('anthropic')     → 'anthropic'
 */
export function toIconSlug(name: string): string {
  return name
    .trim()
    .toLowerCase()
    .replace(/[\s_.,/\\]+/g, '-')  // spaces / separators → hyphen
    .replace(/[^a-z0-9-]/g, '')    // strip remaining non-alphanumeric
    .replace(/-+/g, '-')            // collapse consecutive hyphens
    .replace(/^-+|-+$/g, '');       // trim leading / trailing hyphens
}

/**
 * Returns the canonical public path for an icon.
 *
 * @param subfolder - The subfolder inside public/icons/ (e.g. 'logos', 'connectors')
 * @param name      - The raw name to slugify (e.g. 'openAI', 'Google Gemini')
 * @returns Path like `/icons/logos/openai.svg`
 */
export function toIconPath(subfolder: string, name: string): string {
  return `/icons/${subfolder}/${toIconSlug(name)}.svg`;
}

/** "Ada Lovelace" → "Ada L"; a single name is kept as is. */
export function shortUserName(fullName: string | null | undefined): string {
  const parts = (fullName ?? '').trim().split(/\s+/).filter(Boolean);
  if (parts.length > 1) return `${parts[0]} ${parts[parts.length - 1][0]}`;
  return parts[0] ?? '';
}

/** A user's name, else their email, else `null`. */
export function userDisplayName(user: { name?: string | null; email?: string | null } | null | undefined): string | null {
  return user?.name?.trim() || user?.email?.trim() || null;
}
