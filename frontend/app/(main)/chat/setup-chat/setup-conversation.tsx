'use client';

import React, { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, IconButton, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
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
        <Text size="4" weight="medium" style={{ color: 'var(--slate-12)' }}>
          {t('setupChat.title')}
        </Text>
        <IconButton
          variant="ghost"
          color="gray"
          size="2"
          className="touch-hit"
          aria-label={t('setupChat.close')}
          onClick={onClose}
        >
          <MaterialIcon name="close" size={18} color="var(--slate-11)" />
        </IconButton>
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
                ? { animation: `conversationIn 300ms ease-out ${arriving++ * LINE_GAP_MS}ms both` }
                : undefined
            }
          >
            <Box
              style={{
                maxWidth: '88%',
                padding: 'var(--space-2) var(--space-3)',
                borderRadius: 'var(--radius-3)',
                background: you ? 'var(--accent-3)' : 'var(--olive-2)',
                border: you ? undefined : '1px solid var(--olive-4)',
              }}
            >
              <Text size="2" style={{ color: 'var(--slate-12)', whiteSpace: 'pre-line' }}>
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
