'use client';

import { Flex, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { Card } from '@/app/components/ui/card';
import { IconTile } from '@/app/components/ui/icon-tile';
import type { OAuthClient } from '../types';

export interface OAuthApplicationCardProps {
  client: OAuthClient;
  onManage: (client: OAuthClient) => void;
}

export function OAuthApplicationCard({ client, onManage }: OAuthApplicationCardProps) {
  const { t } = useTranslation();

  const scopeCount = client.allowedScopes?.length ?? 0;
  const scopesBadgeText =
    scopeCount === 1
      ? t('workspace.oauth2.scopesBadgeOne', { count: scopeCount })
      : t('workspace.oauth2.scopesBadgeMany', { count: scopeCount });

  const subtitle =
    typeof client.description === 'string' && client.description.trim().length > 0
      ? client.description.trim()
      : client.clientId?.trim() || '…';

  const creator = client.createdByName?.trim() || client.createdByEmail?.trim();

  return (
    <Card padding="sm" style={{ height: '100%' }}>
      <Flex direction="column" gap="4" height="100%">
        <Flex direction="column" gap="3" flexGrow="1" minWidth="0">
          <IconTile icon="vpn_key" />
          <Flex direction="column" gap="1">
            <Text size="3" weight="medium" style={{ color: 'var(--text-primary)', overflowWrap: 'anywhere' }}>
              {client.name}
            </Text>
            <Text
              size="2"
              style={{
                color: 'var(--text-secondary)',
                display: '-webkit-box',
                WebkitLineClamp: 2,
                WebkitBoxOrient: 'vertical',
                overflow: 'hidden',
                overflowWrap: 'anywhere',
              }}
              title={subtitle}
            >
              {subtitle}
            </Text>
            {creator ? (
              <Text size="1" style={{ color: 'var(--text-secondary)', wordBreak: 'break-word' }}>
                {t('workspace.oauth2.createdBy', { name: creator })}
              </Text>
            ) : null}
          </Flex>
          <Flex gap="2" wrap="wrap">
            <Badge icon="check">{scopesBadgeText}</Badge>
            {client.status === 'suspended' ? (
              <Badge tone="warning">{t('workspace.oauth2.manageApplication.statusSuspended')}</Badge>
            ) : null}
          </Flex>
        </Flex>

        <Button intent="secondary" icon="settings" type="button" onClick={() => onManage(client)} style={{ width: '100%' }}>
          {t('workspace.oauth2.manage')}
        </Button>
      </Flex>
    </Card>
  );
}
