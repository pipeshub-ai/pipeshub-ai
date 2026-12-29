'use client';

import { Flex } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';

/** Names as badges that wrap; a long one breaks inside its badge instead of being cut. */
export function NameBadges({ names }: { names: string[] }) {
  return (
    <Flex wrap="wrap" gap="1">
      {[...new Set(names)].map((name) => (
        <Badge key={name} style={{ whiteSpace: 'normal', overflowWrap: 'anywhere' }}>
          {name}
        </Badge>
      ))}
    </Flex>
  );
}
