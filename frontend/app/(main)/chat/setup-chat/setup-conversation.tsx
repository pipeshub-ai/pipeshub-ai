'use client';

import React, { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Text } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import type { SetupLine } from './transcript';

const LINE_GAP_MS = 400;

/**
 * "Set up PipesHub": a scripted conversation, worked out from what is set up (no model answers it: there may be
 * none yet). Lines already there when it mounts show at once; lines added while it is open arrive one at a time.
 */
export function SetupConversation({ lines, onClose }: { lines: readonly SetupLine[]; onClose: () => void }) {
  const { t } = useTranslation();
  const [shownAtMount] = useState(() => new Set(lines.map((l) => l.id)));
  const endRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    endRef.current?.scrollIntoView?.({ block: 'end', behavior: 'smooth' });
  }, [lines.length]);

  let arriving = 0;
  return (
    <Flex direction="column" gap="3" style={{ width: '100%' }} aria-live="polite">
      <Flex align="center" justify="between" gap="2">
        <Text size="3" weight="medium" style={{ color: 'var(--text-primary)' }}>
          {t('setupChat.title')}
        </Text>
        <IconButton
          size="md"
          icon="close"
          aria-label={t('setupChat.close')}
          onClick={onClose}
        />
      </Flex>
      {lines.map((line) => {
        const isNew = !shownAtMount.has(line.id);
        const you = line.who === 'you';
        return (
          <Flex
            key={line.id}
            justify={you ? 'end' : 'start'}
            style={
              isNew
                ? { animation: `conversationIn var(--motion-page) var(--motion-ease-settle) ${arriving++ * LINE_GAP_MS}ms both` }
                : undefined
            }
          >
            <Box
              style={{
                maxWidth: '88%',
                padding: 'var(--space-2) var(--space-3)',
                borderRadius: 'var(--radius-3)',
                background: you ? 'var(--accent-3)' : 'var(--surface-subtle)',
                border: you ? undefined : '1px solid var(--border-default)',
              }}
            >
              <Text size="2" style={{ color: 'var(--text-primary)', whiteSpace: 'pre-line' }}>
                {t(line.key)}
              </Text>
            </Box>
          </Flex>
        );
      })}
      <div ref={endRef} />
    </Flex>
  );
}
