'use client';

import React, { useEffect, useMemo, useState } from 'react';
import { Box, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MemoriesApi, type Memory } from '@/app/(main)/workspace/memories/api';
import { displaySafe } from '@/lib/utils/display-safe';
import { parseArgs } from '../../approval-preview';
import { MarkedText } from './display-safety';

/** The memory a `forget_memory` call names, from its arguments; null when they name none. */
export function forgetMemoryIdOf(args: string): string | null {
  const parsed = parseArgs(args);
  if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) return null;
  const id = (parsed as Record<string, unknown>)['memory_id'];
  return typeof id === 'string' && id.trim() !== '' ? id : null;
}

/**
 * The memory a forget card is about, read as the viewer (ADR-MEM-04 D2): only its owner reads it, so the run's person
 * sees its words and anyone else viewing the conversation sees none. Never journaled; null until read, or when the
 * viewer may not read it.
 */
export function useForgetCardMemory(args: string): Memory | null {
  const memoryId = useMemo(() => forgetMemoryIdOf(args), [args]);
  const [read, setRead] = useState<{ memoryId: string; memory: Memory | null } | null>(null);
  useEffect(() => {
    if (memoryId === null) return undefined;
    let current = true;
    MemoriesApi.get(memoryId).then(
      (memory) => {
        if (current) setRead({ memoryId, memory });
      },
      () => {
        if (current) setRead({ memoryId, memory: null });
      },
    );
    return () => {
      current = false;
    };
  }, [memoryId]);
  return read !== null && read.memoryId === memoryId ? read.memory : null;
}

/** The forget card's body: the memory in its owner's words and what forgetting it does. */
export function MemoryForgetSummary({ args }: { args: string }) {
  const { t } = useTranslation();
  const memory = useForgetCardMemory(args);
  return (
    <Box data-testid="memory-forget-summary">
      <Text as="div" size="1" color="gray">
        {memory === null
          ? t('approvalCard.forgetMemory.unknown')
          : t(memory.scope === 'session' ? 'approvalCard.forgetMemory.here' : 'approvalCard.forgetMemory.about')}
      </Text>
      {memory !== null && (
        <Text as="div" size="2" style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>
          {/* As every decision surface: a bidi control or invisible character shows as a marker, never reorders it. */}
          “<MarkedText text={displaySafe(memory.content, 'prose')} />”
        </Text>
      )}
      <Text as="div" size="1" color="gray" style={{ marginTop: 'var(--space-1)' }}>
        {t('approvalCard.forgetMemory.note')}
      </Text>
    </Box>
  );
}
