'use client';

import { useTranslation } from 'react-i18next';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { IconButton } from '@/app/components/ui/icon-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ConnectorIcon } from '@/app/components/ui';
import { CatalogCard } from '@/app/(main)/workspace/components/catalog-card';
import type { ActionCatalogItem } from '../types';

export type ActionCardCta = 'setup' | 'configure' | 'authenticate' | 'unavailable';

interface ActionCardProps {
  item: ActionCatalogItem;
  cta: ActionCardCta;
  ctaLabel: string;
  /** When false, merged-type cards omit the trailing “+” (e.g. personal browse). */
  showQuickAdd?: boolean;
  onCta?: (item: ActionCatalogItem) => void;
  onCardClick?: (item: ActionCatalogItem) => void;
}

const CTA_ICON: Record<ActionCardCta, string> = {
  setup: 'add',
  configure: 'tune',
  authenticate: 'vpn_key',
  unavailable: 'block',
};

export function ActionCard({
  item,
  cta,
  ctaLabel,
  showQuickAdd = true,
  onCta,
  onCardClick,
}: ActionCardProps) {
  const { t } = useTranslation();

  const isMergedType = item.rowKind === 'byToolsetType';
  const authenticatedCount = isMergedType ? item.instances.filter((i) => i.isAuthenticated).length : 0;
  const needsAuthCount = isMergedType ? item.instances.length - authenticatedCount : 0;
  const hasInstances = isMergedType && item.hasOrgInstance;

  const opens =
    cta !== 'unavailable' && Boolean(onCardClick) && (item.rowKind === 'byInstance' || hasInstances);

  return (
    <CatalogCard
      logo={
        item.toolsetType ? <ConnectorIcon type={item.toolsetType} size={18} /> : <MaterialIcon name="extension" size={18} />
      }
      title={item.title}
      description={item.description}
      onOpen={opens ? () => onCardClick?.(item) : undefined}
      corner={
        hasInstances && !item.isUserAuthenticated && needsAuthCount > 0 ? (
          <Badge tone="warning" icon="vpn_key">
            {t('workspace.actions.card.authNeededBadge')}
          </Badge>
        ) : undefined
      }
      status={
        hasInstances && (
          <>
            {authenticatedCount > 0 && (
              <Badge tone="success" dot>
                {authenticatedCount === 1
                  ? t('workspace.actions.card.activeOne')
                  : t('workspace.actions.card.activeMany', { count: authenticatedCount })}
              </Badge>
            )}
            {needsAuthCount > 0 && (
              <Badge tone="warning" dot>
                {needsAuthCount === 1
                  ? t('workspace.actions.card.inactiveOne')
                  : t('workspace.actions.card.inactiveMany', { count: needsAuthCount })}
              </Badge>
            )}
          </>
        )
      }
      action={
        !hasInstances ? (
          <Button
            type="button"
            intent="secondary"
            size="sm"
            icon={CTA_ICON[cta]}
            disabled={cta === 'unavailable'}
            onClick={(e) => {
              e.stopPropagation();
              onCta?.(item);
            }}
          >
            {ctaLabel}
          </Button>
        ) : showQuickAdd ? (
          <IconButton
            type="button"
            intent="secondary"
            icon="add"
            tooltip
            aria-label={t('workspace.actions.cta.add')}
            onClick={(e) => {
              e.stopPropagation();
              onCta?.(item);
            }}
          />
        ) : undefined
      }
    />
  );
}
