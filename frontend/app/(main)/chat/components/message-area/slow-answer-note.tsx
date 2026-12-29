'use client';

import React, { useEffect, useState } from 'react';
import { Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import type { MessagePart, StatusMessage } from '@/chat/types';

export const SLOW_ANSWER_MS = 30_000;

interface SlowAnswerNoteProps {
  /** What the answer shows so far: any change of it is progress, and the wait starts again. */
  content?: string;
  parts?: MessagePart[];
  status: StatusMessage;
}

/** Under "Thinking…" once nothing has moved for a while. The live region is there before its words, so they are read out. */
export function SlowAnswerNote({ content, parts, status }: SlowAnswerNoteProps) {
  const { t } = useTranslation();
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    const timer = setTimeout(() => setSlow(true), SLOW_ANSWER_MS);
    return () => {
      clearTimeout(timer);
      setSlow(false);
    };
  }, [content, parts, status.status, status.message]);
  return (
    // As the status line: the list does not follow it.
    <div role="status" {...(slow ? { 'data-status-line': '' } : {})}>
      {slow ? (
        <Text as="p" size="1" style={{ margin: 0, marginBottom: 'var(--space-2)', color: 'var(--text-secondary)' }}>
          {t('chatStream.takingLonger')}
        </Text>
      ) : null}
    </div>
  );
}
