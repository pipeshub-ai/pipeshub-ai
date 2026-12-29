'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Code, Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { EmptyState } from '@/app/components/ui/empty-state';
import { LoadFailed } from '@/app/(main)/workspace/components/load-failed';
import { useCopyText } from '@/lib/hooks/use-copy-text';
import type { ProcessedError } from '@/lib/api/api-error';

/** In place of content that could not be read. Never the empty state, which would say there is nothing. */
export function ReadFailed({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  const { t } = useTranslation();
  if ((error as ProcessedError | undefined)?.statusCode === 403) {
    return (
      <Box role="alert">
        <EmptyState
          icon={<MaterialIcon name="lock" size={32} color="var(--text-secondary)" />}
          title={t('workspace.customSources.noPermissionTitle')}
          description={t('workspace.customSources.noPermission')}
        />
      </Box>
    );
  }
  return <LoadFailed onRetry={onRetry} />;
}

/** A value to carry to another program, with a button that copies it. */
export function CopyValue({ label, value, secret = false }: { label: string; value: string; secret?: boolean }) {
  const { t } = useTranslation();
  const { copied, copy } = useCopyText();
  const [failed, setFailed] = React.useState(false);
  return (
    <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
      <Text size="2" weight="medium">
        {label}
      </Text>
      <Flex gap="2" align="start" wrap="wrap">
        <Code
          size="2"
          variant="soft"
          color="gray"
          data-secret={secret || undefined}
          style={{ flex: '1 1 12rem', minWidth: 0, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}
        >
          {value}
        </Code>
        <Button
          type="button"
          size="sm"
          intent="secondary"
          aria-label={t('workspace.customSources.copyNamed', { name: label })}
          onClick={async () => setFailed(!(await copy(value)))}
        >
          {copied ? t('workspace.customSources.copied') : t('workspace.customSources.copy')}
        </Button>
      </Flex>
      {failed ? (
        <Text size="1" role="alert" style={{ color: 'var(--amber-11)' }}>
          {t('workspace.customSources.copyFailed')}
        </Text>
      ) : null}
    </Flex>
  );
}
