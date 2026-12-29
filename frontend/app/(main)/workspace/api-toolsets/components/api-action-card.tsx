'use client';

import { useTranslation } from 'react-i18next';
import { DropdownMenu, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import type { Tone } from '@/app/components/ui/design-config';
import { IconButton } from '@/app/components/ui/icon-button';
import { IconMenuItem } from '@/app/components/ui/icon-menu-item';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { CatalogCard } from '@/app/(main)/workspace/components/catalog-card';
import { connectionCta, connectionStatus, kindCounts, type ConnectionStatus } from '../toolset-form';
import type { ApiToolset } from '../types';

const STATUS_LOOK: Record<ConnectionStatus, { icon: string; tone: Tone }> = {
  connected: { icon: 'check_circle', tone: 'success' },
  open: { icon: 'public', tone: 'neutral' },
  notConnected: { icon: 'vpn_key', tone: 'warning' },
};

interface ApiActionCardProps {
  toolset: ApiToolset;
  isAdmin: boolean;
  /** Opens the connection panel: the card body and its button. */
  onOpen: () => void;
  /** Admin only: the card gets a menu with these. */
  onEdit?: () => void;
  onDelete?: () => void;
}

/** An API action in the Actions catalog, the same card as the app actions beside it. */
export function ApiActionCard({ toolset, isAdmin, onOpen, onEdit, onDelete }: ApiActionCardProps) {
  const { t } = useTranslation();
  const status = connectionStatus(toolset);
  const counts = kindCounts(toolset.operations);

  return (
    <CatalogCard
      role="group"
      aria-label={toolset.name}
      logo={<MaterialIcon name="api" size={18} color="var(--accent-11)" />}
      title={toolset.name}
      meta={t(`workspace.apiToolsets.authType.${toolset.authType}`)}
      description={
        toolset.description ||
        (toolset.specTitle !== toolset.name ? toolset.specTitle : t('workspace.apiToolsets.card.fallbackDescription'))
      }
      onOpen={onOpen}
      corner={
        onEdit || onDelete ? (
          <DropdownMenu.Root>
            <DropdownMenu.Trigger>
              <IconButton
                icon="more_horiz"
                aria-label={t('workspace.apiToolsets.cta.more', { name: toolset.name })}
                onClick={(e) => e.stopPropagation()}
              />
            </DropdownMenu.Trigger>
            <DropdownMenu.Content size="1" align="end" onClick={(e) => e.stopPropagation()}>
              {onEdit ? (
                <IconMenuItem icon="edit" onSelect={onEdit}>
                  {t('workspace.apiToolsets.cta.edit')}
                </IconMenuItem>
              ) : null}
              {onDelete ? (
                <IconMenuItem icon="delete" color="red" onSelect={onDelete}>
                  {t('workspace.apiToolsets.cta.delete')}
                </IconMenuItem>
              ) : null}
            </DropdownMenu.Content>
          </DropdownMenu.Root>
        ) : undefined
      }
      status={
        <Badge tone={STATUS_LOOK[status].tone} icon={STATUS_LOOK[status].icon}>
          {t(`workspace.apiToolsets.status.${status}`)}
        </Badge>
      }
      action={
        <Button
          type="button"
          intent="secondary"
          size="sm"
          icon={status === 'notConnected' ? 'link' : 'tune'}
          onClick={(e) => {
            e.stopPropagation();
            onOpen();
          }}
        >
          {t(connectionCta(toolset, isAdmin))}
        </Button>
      }
    >
      <Text size="1" style={{ color: 'var(--text-secondary)' }}>
        {(['read', 'write', 'destructive'] as const)
          .filter((kind) => counts[kind] > 0)
          .map((kind) => t(`workspace.apiToolsets.kindCount.${kind}`, { count: counts[kind] }))
          .join(' · ')}
      </Text>
    </CatalogCard>
  );
}
