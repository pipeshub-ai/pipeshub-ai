'use client';

import { Box, Button, Flex, ScrollArea, Text } from '@radix-ui/themes';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

const MAX_CHARS = 400_000;

/** The last answer from the server as JSON, already redacted by it: what an agent or a script would get. */
export function RawView({ value }: { value: unknown }) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  if (value === null || value === undefined) {
    return <Flex align="center" justify="center" style={{ height: '100%' }}><Text size="2" color="gray">{t('dataExplorer.raw.empty')}</Text></Flex>;
  }
  const text = JSON.stringify(value, null, 2);
  const shown = text.length > MAX_CHARS ? `${text.slice(0, MAX_CHARS)}\n… ${t('dataExplorer.raw.cut', { n: (text.length - MAX_CHARS).toLocaleString() })}` : text;
  return (
    <Flex direction="column" style={{ height: '100%', minHeight: 0 }}>
      <Flex justify="end" px="3" py="2">
        <Button size="1" variant="soft" color="gray" onClick={() => void navigator.clipboard?.writeText(text).then(() => {
          setCopied(true);
          setTimeout(() => setCopied(false), 1200);
        })}>
          <MaterialIcon name={copied ? 'check' : 'content_copy'} size={14} />{copied ? t('dataExplorer.inspector.copied') : t('dataExplorer.raw.copy')}
        </Button>
      </Flex>
      <ScrollArea type="auto" style={{ flex: 1, minHeight: 0 }}>
        <Box asChild p="3">
          <pre style={{ margin: 0, fontFamily: 'var(--code-font-family)', fontSize: 12, lineHeight: 1.5, color: 'var(--gray-12)', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>
            {shown}
          </pre>
        </Box>
      </ScrollArea>
    </Flex>
  );
}
