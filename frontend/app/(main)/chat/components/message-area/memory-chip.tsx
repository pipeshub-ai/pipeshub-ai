'use client';

import React from 'react';
import NextLink from 'next/link';
import { Flex, Link, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { MessagePart, TurnMemories } from '../../types';

/** The tool a durable run keeps a memory with (`harness_core.memories.REMEMBER_TOOL`), as the model calls it. */
const REMEMBER_TOOLS: ReadonlySet<string> = new Set(['remember', 'memory__remember']);

/** Whether the turn kept something in the user's memories: a `remember` call that completed. */
export function savedMemory(parts: readonly MessagePart[] | undefined): boolean {
  return (parts ?? []).some(
    (part) =>
      part.type === 'tool_call' &&
      part.status === 'completed' &&
      part.toolName !== undefined &&
      REMEMBER_TOOLS.has(part.toolName),
  );
}

/**
 * Which line the answer shows (ADR-MEM-03 D2). Once Node has counted the turn (`turn`), the count decides, whatever
 * wrote it (the after-turn pass leaves no step): "saved" when something was kept, "waiting" when all of it waits for
 * review, nothing when it was discarded. Before that, or for an older answer, a completed `remember` step says saved.
 */
export function memoryChipState(
  parts: readonly MessagePart[] | undefined,
  turn: TurnMemories | null,
): 'saved' | 'waiting' | null {
  if (turn !== null) {
    if (turn.saved > 0) return 'saved';
    if (turn.waiting > 0) return 'waiting';
    if (turn.settling === 0) return null;
  }
  return savedMemory(parts) ? 'saved' : null;
}

/**
 * "Saved to your memories · Review" (UX3, R1 F17): the agent keeping
 * something about the user is said where it happens, with the way to see it.
 */
export function MemoryChip({
  parts,
  turn = null,
}: {
  parts: readonly MessagePart[] | undefined;
  turn?: TurnMemories | null;
}) {
  const { t } = useTranslation();
  const state = memoryChipState(parts, turn);
  if (state === null) return null;
  return (
    <Flex align="center" gap="1" data-testid="memory-chip" style={{ marginTop: 'var(--space-2)' }}>
      <MaterialIcon name="memory" size={14} color="var(--text-secondary)" />
      <Text size="1" color="gray">
        {t(state === 'saved' ? 'memoryChip.saved' : 'memoryChip.waiting')} ·{' '}
      </Text>
      <Link asChild size="1">
        <NextLink href="/workspace/memories">{t('memoryChip.review')}</NextLink>
      </Link>
    </Flex>
  );
}
