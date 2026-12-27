import type { ThreadMessageLike } from '@assistant-ui/react';
import { AgentsApi } from '@/app/(main)/agents/api';
import { ChatApi } from '../api';
import { getThreadMessagePlainText, loadHistoricalMessages, prependOlderRows } from '../runtime';
import { emptyCitationMaps, type CitationMaps } from '../components/message-area/response-tabs/citations';
import type { CitedAnswer } from './cited-answer';
import type { ConversationMessage, MessagePart } from '../types';
import { allReplies } from './earlier-replies';
import { stripAnswerMarkers } from './parse-download-markers';
import { saveTextFile } from './save-text-file';
import { safeFileStem } from './file-name';
import { chatExtension } from '@/config';
import { answerErrorText, isCutOffAnswer } from '../harness-errors';
import type { RowCustom } from '../chat-extension';

export interface ExportLabels {
  you: string;
  assistant: string;
  sources: string;
}

/**
 * Every stored message of a chat, oldest first. The API returns the newest page first, so each
 * further page goes in front. A page is only asked for because the one before reported older
 * messages, so a later page that adds nothing means those were not retrieved. It fails the export,
 * whatever that page says about more history: saving would drop older messages, or loop forever.
 */
export async function fetchAllConversationRows(
  conversationId: string,
  agentId?: string | null,
): Promise<ConversationMessage[]> {
  let rows: ConversationMessage[] = [];
  for (let page = 1; ; page += 1) {
    const detail = agentId
      ? await AgentsApi.fetchAgentConversation(agentId, conversationId, { page })
      : await ChatApi.fetchConversation(conversationId, page);
    const next = prependOlderRows(rows, detail.messages);
    if (next === rows) {
      if (page > 1) throw new Error(`Chat history page ${page} added no messages after page ${page - 1} reported older ones`);
      break;
    }
    rows = next;
    if (!detail.pagination.hasNextPage) break;
  }
  return rows;
}

/** What the chat shows for an answer: every reply its run gave, without the markers that become download cards. */
function answerOf(message: ThreadMessageLike): CitedAnswer {
  const last = stripAnswerMarkers(getThreadMessagePlainText(message)).trim();
  const parts = message.metadata?.custom?.persistedParts as MessagePart[] | undefined;
  const maps = message.metadata?.custom?.citationMaps as CitationMaps | undefined;
  const all = allReplies(parts, last, maps ?? emptyCitationMaps());
  return { ...all, text: chatExtension.answer.toPlainText(all.text) };
}

function escapeLinkText(text: string): string {
  return text.replace(/[[\]\\]/g, '\\$&');
}

// A source link comes from stored data, so only a web address is turned into a link.
function safeLinkTarget(url: string | undefined): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
    // A `)` or a space in the address would end the Markdown link early.
    return parsed.href.replace(/[()\s]/g, (c) => `%${c.charCodeAt(0).toString(16).toUpperCase().padStart(2, '0')}`);
  } catch {
    return null;
  }
}

function sourceLines(text: string, maps: CitationMaps): string[] {
  const cited = new Set<number>();
  // `items[1]` in code is an index, not a source: the chat only turns `[N]` outside code into a badge.
  const prose = text.replace(/```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`/g, '');
  for (const match of prose.matchAll(/\[(\d+)\]/g)) cited.add(Number(match[1]));
  const lines: string[] = [];
  for (const index of [...cited].sort((a, b) => a - b)) {
    const citation = maps.citations[maps.citationsOrder[index]];
    if (!citation) continue;
    const name = escapeLinkText(citation.recordName);
    const target = safeLinkTarget(citation.webUrl);
    lines.push(target ? `- [${index}] [${name}](${target})` : `- [${index}] ${name}`);
  }
  return lines;
}

export function buildConversationMarkdown(
  title: string,
  messages: ThreadMessageLike[],
  labels: ExportLabels,
): string {
  const blocks: string[] = [];
  const heading = title.trim();
  if (heading) blocks.push(`# ${heading}`);

  for (const message of messages) {
    if (message.role === 'user') {
      const text = getThreadMessagePlainText(message).trim();
      const author = chatExtension.answer.questionAuthorName((message.metadata?.custom ?? {}) as RowCustom);
      if (text) blocks.push(`## ${author ?? labels.you}\n\n${text}`);
    } else if (message.role === 'assistant') {
      const { text, citationMaps } = answerOf(message);
      if (!text) continue;
      const sources = sourceLines(text, citationMaps);
      const block = [`## ${labels.assistant}`, text];
      // A cut-off answer is exported with its notice, never as if it were complete.
      const failure = message.metadata?.custom?.streamError as { code?: string } | undefined;
      const notice = isCutOffAnswer(failure?.code) ? answerErrorText(failure?.code) : null;
      if (notice) block.push(`> ${notice}`);
      if (sources.length > 0) block.push(`**${labels.sources}**\n\n${sources.join('\n')}`);
      blocks.push(block.join('\n\n'));
    }
  }
  return `${blocks.join('\n\n')}\n`;
}

/** A name every operating system accepts: no path or reserved characters, no trailing dot. */
export function exportFileName(title: string): string {
  return `${safeFileStem(title, { maxChars: 80, fallback: 'chat' })}.md`;
}

export async function exportConversation(input: {
  conversationId: string;
  title: string;
  agentId?: string | null;
  labels: ExportLabels;
}): Promise<void> {
  const rows = await fetchAllConversationRows(input.conversationId, input.agentId);
  const markdown = buildConversationMarkdown(input.title, loadHistoricalMessages(rows).messages, input.labels);
  saveTextFile(exportFileName(input.title), markdown, 'text/markdown');
}
