'use client';

import { useTranslation } from 'react-i18next';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { IconButton } from '@/app/components/ui/icon-button';
import { ConnectorIcon } from '@/app/components/ui';
import { CatalogCard } from '@/app/(main)/workspace/components/catalog-card';
import { PermissionLockIcon } from '@/config';
import type { Connector } from '../types';

interface ConnectorCardProps {
  connector: Connector;
  /** 'registry' cards show "+ Setup" button. 'active' cards show instance badge. */
  variant: 'registry' | 'active';
  /** Number of instances with isActive=true. */
  activeInstanceCount?: number;
  /** Number of instances with isActive=false. */
  inactiveInstanceCount?: number;
  /** Fired when "+ Setup" is clicked (registry / first-time setup). */
  onSetup?: (connector: Connector) => void;
  /**
   * Fired when the "+" control is clicked on an active connector card
   * (add another instance — must not reuse an existing instance `_key`).
   */
  onAddInstance?: (connector: Connector) => void;
  /** Fired when the card body is clicked (navigate to type page). */
  onCardClick?: (connector: Connector) => void;
  /** False: an active card has no "+". */
  canAdd?: boolean;
  /** Show lock on labelled Setup (catalog + icon still uses the denied dialog). */
  setupPermissionDenied?: boolean;
}

export function ConnectorCard({
  connector,
  variant,
  activeInstanceCount = 0,
  inactiveInstanceCount = 0,
  onSetup,
  onAddInstance,
  onCardClick,
  setupPermissionDenied = false,
  canAdd = true,
}: ConnectorCardProps) {
  const { t } = useTranslation();
  const isActive = variant === 'active';

  return (
    <CatalogCard
      data-testid={`connector-card-${connector.type}`}
      logo={<ConnectorIcon type={connector.type} size={18} />}
      title={connector.name}
      description={connector.appDescription}
      onOpen={isActive && onCardClick ? () => onCardClick(connector) : undefined}
      status={
        isActive && (
          <>
            {activeInstanceCount > 0 && (
              <Badge tone="success" dot>
                {activeInstanceCount === 1
                  ? t('workspace.actions.card.activeOne')
                  : t('workspace.actions.card.activeMany', { count: activeInstanceCount })}
              </Badge>
            )}
            {inactiveInstanceCount > 0 && (
              <Badge tone="warning" dot>
                {inactiveInstanceCount === 1
                  ? t('workspace.actions.card.inactiveOne')
                  : t('workspace.actions.card.inactiveMany', { count: inactiveInstanceCount })}
              </Badge>
            )}
          </>
        )
      }
      action={
        isActive ? (
          canAdd && <IconButton
            type="button"
            intent="secondary"
            icon="add"
            tooltip
            data-testid="connector-add-instance"
            aria-label={t('workspace.connectors.addInstance')}
            onClick={(e) => {
              e.stopPropagation();
              (onAddInstance ?? onSetup)?.(connector);
            }}
          />
        ) : (
          <Button
            type="button"
            intent="secondary"
            size="sm"
            icon="add"
            data-testid="connector-setup"
            onClick={(e) => {
              e.stopPropagation();
              if (!setupPermissionDenied) onSetup?.(connector);
            }}
          >
            {t('workspace.actions.cta.setup')}
            {setupPermissionDenied && <PermissionLockIcon />}
          </Button>
        )
      }
    />
  );
}
