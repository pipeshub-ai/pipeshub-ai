'use client';

import { Flex, Heading, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { IconTile } from '@/app/components/ui/icon-tile';
import { useCopyText } from '@/lib/hooks/use-copy-text';

/**
 * One page for revoked, never-had and deleted, so it confirms nothing about which.
 * Copies an id and a time only: no names, which could themselves be restricted.
 */
/** `onBack` is the way out: the page replaces a record view that had its own Back button. */
export function NoAccessPage({ recordId, onBack }: { recordId?: string; onBack?: () => void }) {
  const { t } = useTranslation();
  const { copied, copy } = useCopyText();
  const details = () =>
    [recordId && `Record: ${recordId}`, `Time: ${new Date().toISOString()}`].filter(Boolean).join('\n');
  return (
    <Flex direction="column" align="center" justify="center" gap="3" p="6" className="enter" style={{ textAlign: 'center' }} data-testid="no-access-page">
      <IconTile icon="lock" size="lg" />
      <Heading as="h1" size="5">{t('accessNotice.noAccess.title')}</Heading>
      <Text size="2" color="gray" style={{ maxWidth: 480 }}>{t('accessNotice.noAccess.body')}</Text>
      <Text size="2" color="gray" style={{ maxWidth: 480 }}>{t('accessNotice.noAccess.justGotAccess')}</Text>
      <Flex gap="2" wrap="wrap" justify="center">
        {onBack ? (
          <Button onClick={onBack}>
            {t('common.back')}
          </Button>
        ) : null}
        <Button intent="secondary" icon="content_copy" onClick={() => void copy(details())}>
          {t('accessNotice.noAccess.copyDetails')}
        </Button>
      </Flex>
      <Text size="1" color="gray" role="status">{copied ? t('accessNotice.noAccess.copied') : ''}</Text>
    </Flex>
  );
}
