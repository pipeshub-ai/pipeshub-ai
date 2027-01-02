'use client';

import { Text } from '@radix-ui/themes';
import type { SentencePart } from '../types';

/** What a tile counts, as the server wrote it. Names and values are somebody else's words, so they stand in quote marks and keep their own direction. */
export function Sentence({ parts }: { parts: SentencePart[] }) {
  return (
    <Text as="p" size="1" style={{ color: 'var(--text-secondary)', margin: 0, overflowWrap: 'anywhere' }}>
      {parts.map((part, i) => (part.kind === 'plain' ? <span key={i}>{part.text}</span> : <span key={i}>“<bdi>{part.text}</bdi>”</span>))}
    </Text>
  );
}
