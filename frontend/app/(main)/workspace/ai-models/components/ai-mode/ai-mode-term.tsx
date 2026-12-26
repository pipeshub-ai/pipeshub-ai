'use client';

import React from 'react';
import { Text } from '@radix-ui/themes';
import type { AiModeTerm } from '../../ai-mode-i18n';

/** The id the server sent for a value this build has no words for, in small text for support. */
export function AiModeRawId({ term }: { term: AiModeTerm }) {
  if (!term.rawId) return null;
  return (
    <Text size="1" color="gray" data-testid="ai-mode-raw-id" style={{ fontFamily: 'var(--code-font-family)' }}>
      {term.rawId}
    </Text>
  );
}
