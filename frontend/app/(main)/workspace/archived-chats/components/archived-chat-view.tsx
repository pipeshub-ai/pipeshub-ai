'use client';

import React, { useEffect, useMemo, useState } from 'react';
import { Flex, Box, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { ChatResponse, buildCitationMapsFromApi } from '@/chat/components';
import { ConversationSkeleton } from '@/app/(main)/chat/components/message-area/conversation-skeleton';
import { ChatPixelIcon } from '@/app/components/ui/chat-pixel-icon';
import { chatExtension, chatSlots } from '@/config';
import { useUserStore } from '@/lib/store/user-store';
import type { RowCustom } from '@/app/(main)/chat/chat-extension';
import { UsersApi } from '@/app/(main)/workspace/users/api';
import type { ConversationMessage } from '../types';

interface MessagePair {
  key: string;
  question: string;
  answer: string;
  citationMaps: ReturnType<typeof buildCitationMapsFromApi>;
  /** Who wrote it: a name, `null` for the reader, `undefined` while that isn't known. */
  author: string | null | undefined;
  /** A message that asks nothing: `question` is its text, and no answer belongs to it. */
  message?: true;
}

/** The reader's id, and the names of the others by theirs: the archive's rows say who wrote them by id alone. */
interface Writers {
  me?: string;
  names: ReadonlyMap<string, string>;
}

const NOBODY_NAMED: ReadonlyMap<string, string> = new Map();

const writerIdOf = (msg: ConversationMessage): string | undefined => {
  const { author, authorUserId } = msg as { author?: { userId?: string } | null; authorUserId?: string };
  return author === null ? undefined : author?.userId ?? authorUserId;
};

function writerOf(msg: ConversationMessage, { me, names }: Writers): string | null | undefined {
  const id = writerIdOf(msg);
  if (id !== undefined && id === me) return null;
  const { author = id !== undefined && names.has(id) ? { userId: id, displayName: names.get(id) } : undefined } = msg as { author?: unknown };
  return author === undefined ? undefined : chatExtension.answer.questionAuthorName({ author } as RowCustom) ?? undefined;
}

/** Looks up the people who wrote in the chat; without an answer they stay unnamed. */
function useWriters(messages: ConversationMessage[]): Writers {
  const me = useUserStore((s) => s.profile?.userId);
  const [names, setNames] = useState(NOBODY_NAMED);
  useEffect(() => {
    setNames(NOBODY_NAMED);
    const ids = [...new Set(messages.map(writerIdOf))].filter((id) => id !== undefined && id !== me);
    if (ids.length === 0) return undefined;
    let live = true;
    UsersApi.getUsersByIds(ids, { suppressErrorToast: true })
      .then((users) => {
        if (live) setNames(new Map(users.flatMap((u) => (u.name ? [[u.userId, u.name] as const] : []))));
      })
      .catch(() => undefined);
    return () => {
      live = false;
    };
  }, [messages, me]);
  return useMemo(() => ({ me, names }), [me, names]);
}

/**
 * Group raw ConversationMessage[] into user→bot pairs.
 * A user_query without a following bot_response is kept with an empty answer. A row only the chat extension knows is
 * kept in its place, and does not part a question from its answer.
 */
export function buildMessagePairs(messages: ConversationMessage[], writers: Writers = { names: NOBODY_NAMED }): MessagePair[] {
  const pairs: MessagePair[] = [];
  let unanswered: MessagePair | null = null;

  messages.forEach((msg, index) => {
    const row = chatExtension.history.mapRow(msg, {});
    if (row !== undefined) {
      const own = row && chatExtension.pairs.standalonePair(row, index, { emptyCitationMaps: buildCitationMapsFromApi([]) });
      if (!own || !(own.question || own.answer)) return;
      pairs.push({
        key: msg._id,
        question: own.question,
        answer: own.answer,
        citationMaps: own.citationMaps,
        author: writerOf(msg, writers),
        ...(own.answer ? {} : { message: true as const }),
      });
      return;
    }

    if (msg.messageType === 'bot_response' && unanswered) {
      unanswered.answer = msg.content;
      unanswered.citationMaps = buildCitationMapsFromApi(msg.citations ?? []);
    }
    unanswered = null;
    if (msg.messageType !== 'user_query') return;

    unanswered = {
      key: msg._id,
      question: msg.content,
      answer: '',
      citationMaps: buildCitationMapsFromApi([]),
      author: writerOf(msg, writers),
    };
    pairs.push(unanswered);
  });

  return pairs;
}

// ======================================================
// Sub-components
// ======================================================

function EmptyState() {
  const { t } = useTranslation();
  return (
    <Flex
      direction="column"
      align="center"
      justify="center"
      style={{ height: '100%', width: '100%', gap: 'var(--space-3)' }}
    >
      <ChatPixelIcon
        size={72}
        style={{ opacity: 0.55, color: 'var(--accent-11)' }}
      />
      <Text size="2" style={{ color: 'var(--slate-11)' }}>
        {t('workspace.archivedChats.selectPrompt')}
      </Text>
    </Flex>
  );
}

function AuthorName({ name }: { name: string }) {
  return (
    <Text as="div" size="1" weight="medium" dir="auto" style={{ color: 'var(--slate-11)' }}>
      {name}
    </Text>
  );
}

function PlainMessage({ author, text }: Pick<MessagePair, 'author'> & { text: string }) {
  const { t } = useTranslation();
  const { QueryText } = chatSlots;
  return (
    <Flex direction="column" gap="1" data-testid="archived-message">
      {author !== undefined && <AuthorName name={author ?? t('common.you')} />}
      <Text as="div" size="2" dir="auto" style={{ color: 'var(--slate-12)', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>
        <QueryText text={text} />
      </Text>
    </Flex>
  );
}

function LoadingState() {
  // The conversation's own column and padding, below.
  return (
    <Box style={{ maxWidth: 720, width: '100%', margin: '0 auto', padding: 'var(--space-7) var(--space-6)', boxSizing: 'border-box' }}>
      <ConversationSkeleton />
    </Box>
  );
}

// ======================================================
// Main component
// ======================================================

interface ArchivedChatViewProps {
  conversationTitle: string;
  messages: ConversationMessage[];
  isLoading: boolean;
  error: string | null;
}

export function ArchivedChatView({
  conversationTitle: _conversationTitle,
  messages,
  isLoading,
  error,
}: ArchivedChatViewProps) {
  const { t } = useTranslation();

  const writers = useWriters(messages);
  const messagePairs = useMemo(() => buildMessagePairs(messages, writers), [messages, writers]);

  // ── Render ─────────────────────────────────────────────────────────

  if (isLoading) {
    return <LoadingState />;
  }

  if (error) {
    return (
      <Flex
        align="center"
        justify="center"
        role="alert"
        style={{ height: '100%', width: '100%' }}
      >
        <Text size="2" style={{ color: 'var(--red-11)' }}>
          {error}
        </Text>
      </Flex>
    );
  }

  return (
    <Flex
      direction="column"
      style={{ height: '100%', width: '100%', position: 'relative' }}
    >
      {/* ── Message area ── */}
      <Box
        className="no-scrollbar"
        style={{
          flex: 1,
          overflowY: 'auto',
          padding: '40px 0 var(--space-8)',
          maxWidth: 720,
          width: '100%',
          margin: '0 auto',
        }}
      >
        {messagePairs.length === 0 ? (
          <EmptyState />
        ) : (
          <Flex direction="column" gap="6" style={{ padding: '0 var(--space-6)' }}>
            {/* Message pairs */}
            {messagePairs.map((pair) =>
              pair.message ? (
                <PlainMessage key={pair.key} author={pair.author} text={pair.question} />
              ) : (
                <Box key={pair.key}>
                  {pair.author && <AuthorName name={pair.author} />}
                  <ChatResponse
                    question={pair.question}
                    answer={pair.answer}
                    citationMaps={pair.citationMaps}
                    isStreaming={false}
                    isLastMessage={false}
                    canSend={false}
                  />
                </Box>
              )
            )}
          </Flex>
        )}
      </Box>

    </Flex>
  );
}

/**
 * Shown when no conversation has been selected yet.
 */
export function ArchivedChatsEmptyState() {
  return <EmptyState />;
}
