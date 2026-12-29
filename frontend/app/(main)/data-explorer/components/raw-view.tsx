'use client';

import { Box, Flex, ScrollArea } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { CopyButton } from '@/app/components/ui/copy-button';
import { EmptyState } from '@/app/components/ui/empty-state';

const MAX_CHARS = 400_000;

/** The last answer from the server as JSON, already redacted by it: what an agent or a script would get. */
export function RawView({ value }: { value: unknown }) {
  const { t } = useTranslation();
  if (value === null || value === undefined) {
    return <EmptyState title={t('dataExplorer.raw.empty')} style={{ height: '100%' }} />;
  }
  const text = JSON.stringify(value, null, 2);
  const shown = text.length > MAX_CHARS ? `${text.slice(0, MAX_CHARS)}\n… ${t('dataExplorer.raw.cut', { n: (text.length - MAX_CHARS).toLocaleString() })}` : text;
  return (
    <Flex direction="column" style={{ height: '100%', minHeight: 0 }}>
      <Flex justify="end" px="3" py="2">
        <CopyButton text={text} label={t('dataExplorer.raw.copy')} intent="secondary" tooltip />
      </Flex>
      <ScrollArea type="auto" style={{ flex: 1, minHeight: 0 }}>
        <Box asChild p="3">
          <pre style={{ margin: 0, fontFamily: 'var(--code-font-family)', fontSize: 'var(--font-size-1)', lineHeight: 1.5, color: 'var(--text-primary)', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>
            {shown}
          </pre>
        </Box>
      </ScrollArea>
    </Flex>
  );
}
