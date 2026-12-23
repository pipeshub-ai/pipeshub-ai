'use client';

import { useState } from 'react';
import { Badge, Flex, Text, Button } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { OAuthClient } from '../types';

export interface OAuthApplicationCardProps {
  client: OAuthClient;
  onManage: (client: OAuthClient) => void;
}

export function OAuthApplicationCard({ client, onManage }: OAuthApplicationCardProps) {
  const { t } = useTranslation();
  const [isHovered, setIsHovered] = useState(false);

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
    <Flex
      direction="column"
      onMouseEnter={() => setIsHovered(true)}
      onMouseLeave={() => setIsHovered(false)}
      style={{
        width: '100%',
        backgroundColor: isHovered ? 'var(--olive-3)' : 'var(--olive-2)',
        border: '1px solid var(--olive-3)',
        borderRadius: 'var(--radius-1)',
        padding: 12,
        gap: 24,
        transition: 'background-color 150ms ease',
      }}
    >
      <Flex direction="column" gap="3" style={{ width: '100%', flex: 1 }}>
        <Flex
          align="center"
          justify="center"
          style={{
            width: 32,
            height: 32,
            padding: 8,
            backgroundColor: 'var(--gray-a2)',
            borderRadius: 'var(--radius-1)',
            flexShrink: 0,
          }}
        >
          <MaterialIcon name="settings" size={16} color="var(--gray-11)" />
        </Flex>

        <Flex direction="column" gap="2" style={{ width: '100%', minWidth: 0 }}>
          <Flex direction="column" gap="1" style={{ width: '100%' }}>
            <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
              {client.name}
            </Text>
            <Text
              size="2"
              style={{
                color: 'var(--gray-11)',
                display: '-webkit-box',
                WebkitLineClamp: 2,
                WebkitBoxOrient: 'vertical',
                overflow: 'hidden',
              }}
              title={subtitle}
            >
              {subtitle}
            </Text>
            {creator ? (
              <Text size="1" style={{ color: 'var(--gray-11)', wordBreak: 'break-word' }}>
                {t('workspace.oauth2.createdBy', { name: creator })}
              </Text>
            ) : null}
          </Flex>
          <Flex gap="2" wrap="wrap">
            <Badge color="blue" size="1" variant="soft">
              <Flex align="center" gap="1">
                <MaterialIcon name="check" size={12} color="var(--blue-11)" />
                <span>{scopesBadgeText}</span>
              </Flex>
            </Badge>
            {client.status === 'suspended' ? (
              <Badge color="orange" size="1" variant="soft">
                {t('workspace.oauth2.manageApplication.statusSuspended')}
              </Badge>
            ) : null}
          </Flex>
        </Flex>
      </Flex>

      <ManageButton
        label={t('workspace.oauth2.manage')}
        onClick={() => onManage(client)}
      />
    </Flex>
  );
}

function ManageButton({ label, onClick }: { label: string; onClick: () => void }) {
  const isMobile = useIsMobile();

  return (
    <Button
      type="button"
      size="2"
      variant="soft"
      color="gray"
      onClick={(e) => {
        e.stopPropagation();
        onClick();
      }}
      style={{ width: '100%', height: isMobile ? 44 : undefined }}
    >
      <MaterialIcon name="settings" size={16} color="currentColor" />
      {label}
    </Button>
  );
}
