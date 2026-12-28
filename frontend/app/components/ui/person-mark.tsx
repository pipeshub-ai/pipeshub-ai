'use client';

import React from 'react';
import { Flex, Text } from '@radix-ui/themes';

// Built at run time: the compile target predates the `u` flag the browsers all support.
const STARTS_WITH_LETTER = new RegExp('^\\p{L}', 'u');

/** One or two initials from a display name. Never derived from an email. */
export function initialsOf(name: string): string {
  const all = name.trim().split(/\s+/).filter(Boolean);
  // Words that start with a letter: a suffix such as "(Contractor)" or "-" gives no initial, unless no word does.
  const lettered = all.filter((w) => STARTS_WITH_LETTER.test(w));
  const words = lettered.length > 0 ? lettered : all;
  if (words.length === 0) return '';
  const first = Array.from(words[0])[0];
  const last = words.length > 1 ? Array.from(words[words.length - 1])[0] : '';
  return (first + last).toUpperCase();
}

export interface PersonMarkProps {
  name: string;
  /** 16 in chips and dense rows, 20 in pickers, 24 in tables. */
  size?: 16 | 20 | 24;
}

/**
 * A person's initials on a rounded square (never a circle): the mark beside a person's name in
 * filters and result details. Decorative: the name is always written next to it.
 */
/** 16 is --space-4; 20 is --space-4 + --space-1 (no single step); 24 is --space-5. Initials are half the box. */
const BOX = { 16: 'var(--space-4)', 20: 'calc(var(--space-4) + var(--space-1))', 24: 'var(--space-5)' } as const;

export function PersonMark({ name, size = 16 }: PersonMarkProps) {
  const box = BOX[size];
  return (
    <Flex
      aria-hidden
      align="center"
      justify="center"
      style={{
        width: box,
        height: box,
        flexShrink: 0,
        borderRadius: 'var(--radius-1)',
        backgroundColor: 'var(--accent-a3)',
      }}
    >
      <Text weight="medium" style={{ color: 'var(--accent-a11)', fontSize: `calc(${box} / 2)`, lineHeight: 1 }}>
        {initialsOf(name)}
      </Text>
    </Flex>
  );
}
