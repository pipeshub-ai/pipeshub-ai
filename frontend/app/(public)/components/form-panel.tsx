'use client';

import React from 'react';
import { Box, Flex } from '@radix-ui/themes';

export interface FormPanelProps {
  children: React.ReactNode;
  /** The form sits in the right column beside AuthHero. */
  splitLayout: boolean;
}

/** The scrolling side of AuthShell: centres the form, and lets a tall one scroll from its top. */
export default function FormPanel({ children, splitLayout }: FormPanelProps) {
  return (
    <Box
      style={{
        flex: splitLayout ? '0 0 43%' : 1,
        backgroundColor: 'var(--color-background)',
        height: '100dvh',
        overflowY: 'auto',
        width: splitLayout ? undefined : '100%',
      }}
    >
      <Flex align="center" justify="center" p={splitLayout ? '7' : '5'} style={{ minHeight: '100%' }}>
        {children}
      </Flex>
    </Box>
  );
}
