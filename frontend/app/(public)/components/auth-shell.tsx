'use client';

import React from 'react';
import { Flex } from '@radix-ui/themes';
import { useAuthWideLayout } from '@/lib/hooks/use-breakpoint';
import AuthHero from './auth-hero';
import FormPanel from './form-panel';

/** Every page that signs someone in: the hero, and the form in one 440px column beside it (alone on a narrow screen). */
export default function AuthShell({ children }: { children: React.ReactNode }) {
  const splitLayout = useAuthWideLayout();
  return (
    <Flex
      direction={splitLayout ? 'row' : 'column'}
      style={{ minHeight: '100dvh', overflow: splitLayout ? 'hidden' : undefined }}
    >
      <AuthHero splitLayout={splitLayout} />
      <FormPanel splitLayout={splitLayout}>
        <Flex direction="column" style={{ width: '100%', maxWidth: 440 }}>
          {children}
        </Flex>
      </FormPanel>
    </Flex>
  );
}
