'use client';

import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text, Button } from '@radix-ui/themes';
import { ConnectorIcon, MaterialIcon } from '@/app/components/ui';
import { PermissionLockIcon } from '@/config';
import type { Connector } from '../types';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';

// ========================================
// Props
// ========================================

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

// ========================================
// ConnectorCard
// ========================================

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
  const [isHovered, setIsHovered] = useState(false);

  return (
    <Flex
      direction="column"
      data-testid={`connector-card-${connector.type}`}
      onMouseEnter={() => setIsHovered(true)}
      onMouseLeave={() => setIsHovered(false)}
      onClick={() => {
        // For active connectors, clicking the card body navigates to type page
        if (variant === 'active' && onCardClick) {
          onCardClick(connector);
        }
      }}
      style={{
        width: '100%',
        backgroundColor: isHovered ? 'var(--olive-3)' : 'var(--olive-2)',
        border: '1px solid var(--olive-3)',
        borderRadius: 'var(--radius-1)',
        padding: 12,
        gap: 24,
        cursor: 'pointer',
        transition: 'background-color 150ms ease',
      }}
    >
      {/* ── Top section: icon + text ── */}
      <Flex direction="column" gap="3" style={{ width: '100%', flex: 1 }}>
        {/* Icon container */}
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
          <ConnectorIcon type={connector.type} size={16} />
        </Flex>

        {/* Title + description */}
        <Flex direction="column" gap="1" style={{ width: '100%' }}>
          <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {connector.name}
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
          >
            {connector.appDescription}
          </Text>
        </Flex>
      </Flex>

      {/* ── Bottom action ── */}
      {variant === 'registry' ? (
        <SetupButton
          permissionDenied={setupPermissionDenied}
          onClick={() => onSetup?.(connector)}
        />
      ) : (
        <ActiveInstanceBar
          name={connector.name}
          activeCount={activeInstanceCount}
          inactiveCount={inactiveInstanceCount}
          onAdd={
            canAdd
              ? () => {
                  if (onAddInstance) {
                    onAddInstance(connector);
                  } else {
                    onSetup?.(connector);
                  }
                }
              : undefined
          }
          onBadgeClick={() => onCardClick?.(connector)}
        />
      )}
    </Flex>
  );
}

// ========================================
// Sub-components
// ========================================

/** "+ Setup" button for registry / unconfigured connectors. */
function SetupButton({
  onClick,
  permissionDenied = false,
}: {
  onClick?: () => void;
  permissionDenied?: boolean;
}) {
  const isMobile = useIsMobile();
  const { t } = useTranslation();

  return (
    <Button
      type="button"
      size="2"
      variant="soft"
      color="gray"
      data-testid="connector-setup"
      onClick={(e) => {
        e.stopPropagation();
        if (permissionDenied) return;
        onClick?.();
      }}
      style={{ width: '100%', height: isMobile ? 44 : undefined, cursor: permissionDenied ? 'not-allowed' : undefined }}
    >
      <MaterialIcon name="add" size={16} color="currentColor" />
      {t('workspace.actions.cta.setup')}
      {permissionDenied && <PermissionLockIcon />}
    </Button>
  );
}

/** Instance badge bar: shows active (green) and/or inactive (amber) pills + "+" add button. */
function ActiveInstanceBar({
  name,
  activeCount,
  inactiveCount,
  onAdd,
  onBadgeClick,
}: {
  name: string;
  activeCount: number;
  inactiveCount: number;
  onAdd?: () => void;
  onBadgeClick?: () => void;
}) {
  const isMobile = useIsMobile();
  const [isAddHovered, setIsAddHovered] = useState(false);
  const { t } = useTranslation();

  const handleBadgeClick = (e: React.MouseEvent) => {
    e.stopPropagation();
    onBadgeClick?.();
  };

  const activeLabel = activeCount === 1 ? t('workspace.actions.card.activeOne') : t('workspace.actions.card.activeMany', { count: activeCount });
  const inactiveLabel = inactiveCount === 1 ? t('workspace.actions.card.inactiveOne') : t('workspace.actions.card.inactiveMany', { count: inactiveCount });

  return (
    <Flex align="center" gap="2" style={{ width: '100%', overflow: 'hidden' }}>
      {/* Scrollable pills container */}
      <Flex
        align="center"
        gap="2"
        className="no-scrollbar"
        style={{ flex: 1, overflowX: 'auto', minWidth: 0 }}
      >
        {/* Active pill */}
        {activeCount > 0 && (
          <button
            type="button"
            aria-label={`${name}: ${activeLabel}`}
            onClick={handleBadgeClick}
            style={{
              appearance: 'none',
              border: 'none',
              outlineOffset: -2, // the row clips a focus ring outside
              // Pills share the row equally and never shrink below their label (the row scrolls instead)
              flex: '1 0 0', minWidth: 'max-content',
              height: isMobile ? 44 : 32, // same as the Set up and + buttons beside it
              borderRadius: 'var(--radius-2)',
              backgroundColor: 'var(--green-a3)',
              paddingBlock: 0,
              paddingInline: 'var(--space-2)',
              cursor: 'pointer',
            }}
          >
            <Text size="1" weight="medium" style={{ color: 'var(--green-a11)', whiteSpace: 'nowrap' }}>
              {activeLabel}
            </Text>
          </button>
        )}

        {/* Inactive pill */}
        {inactiveCount > 0 && (
          <button
            type="button"
            aria-label={`${name}: ${inactiveLabel}`}
            onClick={handleBadgeClick}
            style={{
              appearance: 'none',
              border: 'none',
              outlineOffset: -2, // the row clips a focus ring outside
              // Pills share the row equally and never shrink below their label (the row scrolls instead)
              flex: '1 0 0', minWidth: 'max-content',
              height: isMobile ? 44 : 32, // same as the Set up and + buttons beside it
              borderRadius: 'var(--radius-2)',
              backgroundColor: 'var(--amber-a3)',
              paddingBlock: 0,
              paddingInline: 'var(--space-2)',
              cursor: 'pointer',
            }}
          >
            <Text size="1" weight="medium" style={{ color: 'var(--amber-a11)', whiteSpace: 'nowrap' }}>
              {inactiveLabel}
            </Text>
          </button>
        )}
      </Flex>

      {/* Add button */}
      {onAdd ? <button
        type="button"
        data-testid="connector-add-instance"
        aria-label={t('workspace.connectors.addInstance')}
        onClick={(e) => {
          e.stopPropagation();
          onAdd();
        }}
        onMouseEnter={() => setIsAddHovered(true)}
        onMouseLeave={() => setIsAddHovered(false)}
        style={{
          appearance: 'none',
          margin: 0,
          padding: 0,
          border: 'none',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          width: isMobile ? 44 : 32,
          height: isMobile ? 44 : 32,
          borderRadius: 'var(--radius-2)',
          backgroundColor: isAddHovered ? 'var(--gray-a4)' : 'var(--gray-a3)',
          cursor: 'pointer',
          flexShrink: 0,
          transition: 'background-color 150ms ease',
        }}
      >
        <MaterialIcon name="add" size={16} color="var(--gray-11)" />
      </button> : null}
    </Flex>
  );
}
