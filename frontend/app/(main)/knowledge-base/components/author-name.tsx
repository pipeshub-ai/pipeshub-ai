'use client';

import React from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { PersonMark } from '@/app/components/ui/person-mark';

/** A record's author in the records table: mark and name on one line, the name truncating with its full text in the title. */
export function AuthorName({ name }: { name: string }) {
  return (
    <Flex align="center" gap="2" style={{ minWidth: 0 }}>
      <PersonMark name={name} size={24} />
      <Text
        size="2"
        title={name}
        style={{ color: 'var(--text-primary)', minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
      >
        {name}
      </Text>
    </Flex>
  );
}
