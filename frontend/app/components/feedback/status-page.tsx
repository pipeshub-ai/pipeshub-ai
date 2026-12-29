'use client';

import React from 'react';
import { Box, Flex, Heading } from '@radix-ui/themes';
import type { Tone } from '@/app/components/ui/design-config';
import { IconTile } from '@/app/components/ui/icon-tile';
import { LoaderMark } from '@/app/components/ui/loader-mark';

export interface StatusPageProps {
  title: React.ReactNode;
  /** A line or two under the title. */
  children?: React.ReactNode;
  /** The mark above the title; `loading` shows the page loader instead. */
  icon?: string;
  tone?: Tone;
  loading?: boolean;
  /** Buttons under the text. */
  action?: React.ReactNode;
}

/** A whole page with one message in its middle: the return from a sign-in, a decision taken, a link that ran out. */
export function StatusPage({ title, children, icon, tone = 'neutral', loading = false, action }: StatusPageProps) {
  return (
    <Flex
      align="center"
      justify="center"
      p="5"
      className="viewport-height"
      style={{ width: '100%', overflowY: 'auto', background: 'var(--surface-subtle)' }}
    >
      <Flex
        key={loading ? 'loading' : tone}
        direction="column"
        align="center"
        gap="4"
        className="enter"
        style={{ width: '100%', maxWidth: 432, textAlign: 'center' }}
      >
        {loading ? <LoaderMark size={48} /> : icon && <IconTile size="lg" tone={tone} icon={icon} />}
        <Flex direction="column" gap="1" role={tone === 'danger' ? 'alert' : 'status'} style={{ width: '100%' }}>
          <Heading as="h1" size="4" weight="medium" style={{ textWrap: 'balance', overflowWrap: 'anywhere' }}>
            {title}
          </Heading>
          {children && (
            <Box style={{ color: 'var(--text-secondary)', fontSize: 'var(--font-size-2)', lineHeight: 'var(--line-height-2)', overflowWrap: 'anywhere' }}>
              {children}
            </Box>
          )}
        </Flex>
        {action}
      </Flex>
    </Flex>
  );
}
