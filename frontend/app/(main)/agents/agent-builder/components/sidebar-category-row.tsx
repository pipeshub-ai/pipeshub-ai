'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Text, IconButton, Tooltip } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Fold } from '@/app/components/ui/fold';
import { ConnectorIcon } from '@/app/components/ui';
import { ThemeableAssetIcon, themeableAssetIconPresets } from '@/app/components/ui/themeable-asset-icon';
import { AGENT_TOOLSET_FALLBACK_ICON } from '../display-utils';
import type { ToolsetSidebarStatus } from '../sidebar-toolset-utils';
import { TapAddButton, usePaletteTapAdd } from './sidebar-draggable-row';

function applyDragPayload(e: React.DragEvent, dragType: string, dragData?: Record<string, string>) {
  e.dataTransfer.effectAllowed = 'move';
  e.dataTransfer.setData('application/reactflow', dragType);
  if (dragData) {
    Object.entries(dragData).forEach(([k, v]) => {
      if (v != null) e.dataTransfer.setData(k, v);
    });
  }
}

/** Matches Radix ghost `IconButton` size 1 hit area so status glyphs line up with adjacent IconButtons. */
const CATEGORY_TRAILING_ICON_SLOT: React.CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  justifyContent: 'center',
  flexShrink: 0,
  alignSelf: 'center',
  boxSizing: 'border-box',
  /* ghost size-1: padding var(--space-1) each side + 18px icon */
  minWidth: 'calc(18px + var(--space-1) * 2)',
  minHeight: 'calc(18px + var(--space-1) * 2)',
  lineHeight: 0,
};

/** Stops drag propagation; centers trailing IconButtons with the status glyph slot. */
const CATEGORY_ROW_ACTION_WRAP: React.CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  alignSelf: 'center',
  flexShrink: 0,
  lineHeight: 0,
};

const ellipsisLabel: React.CSSProperties = {
  flex: 1,
  minWidth: 0,
  whiteSpace: 'normal',
  overflowWrap: 'anywhere',
  wordBreak: 'break-word',
  lineHeight: 1.35,
};

function StatusGlyphTooltip({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <Tooltip content={label}>
      <span
        tabIndex={0}
        role="img"
        aria-label={label}
        style={{ ...CATEGORY_TRAILING_ICON_SLOT, outline: 'none' }}
      >
        {children}
      </span>
    </Tooltip>
  );
}

export function SidebarCategoryRow(props: {
  groupLabel: string;
  /** Connector type string (e.g. `"slack"`, `"linear"`). Takes precedence over `groupIcon` — renders via `ConnectorIcon` so brand colors are preserved and Linear/Notion/GitHub get dark-mode invert. */
  groupConnectorType?: string;
  groupIcon?: string;
  /** Used when `groupIcon` URL fails (connector / toolset artwork). */
  groupIconFallbackSrc?: string;
  groupMaterialIcon?: string;
  groupMaterialIconColor?: string;
  itemCount: number;
  isExpanded: boolean;
  onToggle: () => void;
  dragType?: string;
  dragData?: Record<string, string>;
  onDragAttempt?: () => void;
  showConfigureIcon?: boolean;
  onConfigureClick?: () => void;
  /** View-only / locked palette: show configure (or auth) control in a disabled state like palette rows. */
  configureDisabled?: boolean;
  configureDisabledTooltip?: string;
  configureTooltip?: string;
  /** When true, use key icon (service account); else settings */
  configureUseKeyIcon?: boolean;
  configureIconColor?: string;
  toolsetStatus?: ToolsetSidebarStatus;
  /** A line under the row: why a run of this agent could not use it (CPD-11 U6). */
  badge?: React.ReactNode;
  children?: React.ReactNode;
}) {
  const {
    groupLabel,
    groupConnectorType,
    groupIcon,
    groupIconFallbackSrc = AGENT_TOOLSET_FALLBACK_ICON,
    groupMaterialIcon,
    groupMaterialIconColor = 'var(--slate-11)',
    itemCount,
    isExpanded,
    onToggle,
    dragType,
    dragData,
    onDragAttempt,
    showConfigureIcon,
    onConfigureClick,
    configureDisabled = false,
    configureDisabledTooltip,
    configureTooltip,
    configureUseKeyIcon,
    configureIconColor = 'var(--slate-11)',
    toolsetStatus,
    badge,
    children,
  } = props;

  const { t } = useTranslation();
  const dragZoneActive = Boolean(dragType || onDragAttempt);
  const tapAdd = usePaletteTapAdd(dragType ? { ...dragData, 'application/reactflow': dragType } : undefined);

  const statusTooltip =
    toolsetStatus === 'authenticated'
      ? t('agentBuilder.toolsetStatusAuthenticated')
      : toolsetStatus === 'needs_authentication'
        ? t('agentBuilder.toolsetStatusNeedsAuth')
        : toolsetStatus === 'registry'
          ? t('agentBuilder.toolsetStatusRegistry')
          : undefined;

  const openInNewHandler =
    toolsetStatus === 'needs_authentication' && onConfigureClick && !configureDisabled
      ? onConfigureClick
      : undefined;

  /** When configure is locked, {@link openInNewHandler} is never set. */
  const showDisabledAuthControl = configureDisabled && toolsetStatus === 'needs_authentication';

  const gearHandler =
    toolsetStatus !== 'needs_authentication' && showConfigureIcon && onConfigureClick && !configureDisabled
      ? onConfigureClick
      : undefined;

  const showDisabledGear =
    configureDisabled && showConfigureIcon && toolsetStatus !== 'needs_authentication';

  const configureGlyphColor =
    toolsetStatus === 'registry' ? 'var(--red-11)' : configureIconColor;

  const handleDragZoneStart = (e: React.DragEvent) => {
    if (!dragType) {
      e.preventDefault();
      onDragAttempt?.();
      return;
    }
    applyDragPayload(e, dragType, dragData);
  };

  const needsAuthGlyphOnly =
    toolsetStatus === 'needs_authentication' &&
    !openInNewHandler &&
    !showDisabledAuthControl &&
    Boolean(statusTooltip);

  return (
    <Box mb="1" style={{ minWidth: 0 }}>
      <Flex
        align="center"
        gap="1"
        px="2"
        py="2"
        mx="1"
        style={{
          borderRadius: 'var(--radius-1)',
          userSelect: 'none',
          minWidth: 0,
        }}
        className="agent-builder-sidebar-category-row"
      >
        <IconButton
          type="button"
          size="1"
          variant="ghost"
          color="gray"
          className="touch-hit"
          aria-expanded={isExpanded}
          aria-label={isExpanded ? t('agentBuilder.sidebarCollapseTools') : t('agentBuilder.sidebarExpandTools')}
          onClick={(e) => {
            e.stopPropagation();
            onToggle();
          }}
          onPointerDown={(e) => e.stopPropagation()}
          // A ghost button's negative margin pulled it 4px from the row's edge and left 8px above and below.
          style={{ flexShrink: 0, margin: 0 }}
        >
          <MaterialIcon
            name={isExpanded ? 'expand_more' : 'chevron_right'}
            size={16}
            color="var(--slate-11)"
          />
        </IconButton>

        <Flex align="center" gap="1" flexGrow="1" flexShrink="1" style={{ flex: 1, minWidth: 0 }}>
          <Flex
            align="center"
            gap="2"
            flexGrow="1"
            flexShrink="1"
            // No vertical padding: the 24px chevron sets the row's height, so it sits 8px from every edge.
            px="1"
            draggable={dragZoneActive}
            onDragStart={dragZoneActive ? handleDragZoneStart : undefined}
            onPointerDown={(e) => {
              if (dragZoneActive) e.stopPropagation();
            }}
            // Clicking the name opens or closes the group, as the chevron does (it stays the keyboard control).
            onClick={(e) => {
              e.stopPropagation();
              onToggle();
            }}
            style={{
              flex: 1,
              minWidth: 0,
              maxWidth: '100%',
              overflowX: 'hidden',
              cursor: dragType ? 'grab' : 'pointer',
              borderRadius: 'var(--radius-1)',
            }}
          >
            {groupConnectorType ? (
              <Box style={{ flexShrink: 0, lineHeight: 0 }}>
                <ConnectorIcon type={groupConnectorType} size={18} />
              </Box>
            ) : groupIcon ? (
              <ThemeableAssetIcon
                {...themeableAssetIconPresets.agentBuilderCategoryRow}
                src={groupIcon}
                size={18}
                fallbackSrc={groupIconFallbackSrc}
              />
            ) : groupMaterialIcon ? (
              <MaterialIcon name={groupMaterialIcon} size={18} color="var(--slate-11)" style={{ flexShrink: 0 }} />
            ) : (
              <MaterialIcon name="extension" size={18} color="var(--slate-11)" style={{ flexShrink: 0 }} />
            )}
            <Tooltip content={groupLabel}>
              <Text size="2" weight="medium" style={{ ...ellipsisLabel, color: 'var(--slate-12)' }}>
                {groupLabel}
              </Text>
            </Tooltip>
            <Text
              size="1"
              style={{
                flexShrink: 0,
                color: 'var(--slate-11)',
                background: 'var(--olive-3)',
                padding: '2px 6px',
                borderRadius: 'var(--radius-1)',
                fontWeight: 500,
              }}
            >
              {itemCount}
            </Text>
            {toolsetStatus === 'authenticated' && statusTooltip ? (
              <StatusGlyphTooltip label={statusTooltip}>
                <MaterialIcon name="check_circle" size={18} color="var(--accent-11)" />
              </StatusGlyphTooltip>
            ) : null}
            {needsAuthGlyphOnly ? (
              <StatusGlyphTooltip label={statusTooltip!}>
                <MaterialIcon name="open_in_new" size={18} color="var(--amber-11)" />
              </StatusGlyphTooltip>
            ) : null}
          </Flex>

          <Flex align="center" gap="1" className="touch-row" style={{ flexShrink: 0 }}>
            <TapAddButton onTap={tapAdd} />
            {toolsetStatus === 'needs_authentication' ? (
              openInNewHandler ? (
                <Box
                  onClick={(e) => e.stopPropagation()}
                  onPointerDown={(e) => e.stopPropagation()}
                  style={CATEGORY_ROW_ACTION_WRAP}
                >
                  <Tooltip content={configureTooltip || statusTooltip || t('agentBuilder.authenticateShort')}>
                    <IconButton
                      type="button"
                      size="1"
                      variant="ghost"
                      color="gray"
                      className="touch-hit"
                      onClick={(e) => {
                        e.stopPropagation();
                        openInNewHandler();
                      }}
                      aria-label={configureTooltip || statusTooltip || t('agentBuilder.authenticateShort')}
                    >
                      <MaterialIcon name="open_in_new" size={18} color="var(--amber-11)" />
                    </IconButton>
                  </Tooltip>
                </Box>
              ) : showDisabledAuthControl ? (
                <Box
                  onClick={(e) => e.stopPropagation()}
                  onPointerDown={(e) => e.stopPropagation()}
                  style={CATEGORY_ROW_ACTION_WRAP}
                >
                  <Tooltip
                    content={
                      configureDisabledTooltip ||
                      configureTooltip ||
                      statusTooltip ||
                      t('agentBuilder.authenticateShort')
                    }
                  >
                    <IconButton
                      type="button"
                      size="1"
                      variant="ghost"
                      color="gray"
                      disabled
                      aria-label={configureDisabledTooltip || t('agentBuilder.authenticateShort')}
                      style={{ cursor: 'not-allowed', opacity: 0.55 }}
                    >
                      <MaterialIcon name="open_in_new" size={18} color="var(--slate-11)" />
                    </IconButton>
                  </Tooltip>
                </Box>
              ) : null
            ) : null}
            {gearHandler ? (
              <Box
                onClick={(e) => e.stopPropagation()}
                onPointerDown={(e) => e.stopPropagation()}
                style={CATEGORY_ROW_ACTION_WRAP}
              >
                <Tooltip content={configureTooltip || t('agentBuilder.configureShort')}>
                  <IconButton
                    type="button"
                    size="1"
                    variant="ghost"
                    color="gray"
                    className="touch-hit"
                    onClick={(e) => {
                      e.stopPropagation();
                      gearHandler();
                    }}
                    aria-label={configureTooltip || t('agentBuilder.configureShort')}
                  >
                    <MaterialIcon
                      name={configureUseKeyIcon ? 'vpn_key' : 'settings'}
                      size={18}
                      color={configureGlyphColor}
                    />
                  </IconButton>
                </Tooltip>
              </Box>
            ) : showDisabledGear ? (
              <Box
                onClick={(e) => e.stopPropagation()}
                onPointerDown={(e) => e.stopPropagation()}
                style={CATEGORY_ROW_ACTION_WRAP}
              >
                <Tooltip
                  content={configureDisabledTooltip || configureTooltip || t('agentBuilder.configureShort')}
                >
                  <IconButton
                    type="button"
                    size="1"
                    variant="ghost"
                    color="gray"
                    disabled
                    aria-label={configureDisabledTooltip || t('agentBuilder.configureShort')}
                    style={{ cursor: 'not-allowed', opacity: 0.55 }}
                  >
                    <MaterialIcon
                      name={configureUseKeyIcon ? 'vpn_key' : 'settings'}
                      size={18}
                      color="var(--slate-11)"
                    />
                  </IconButton>
                </Tooltip>
              </Box>
            ) : null}
          </Flex>
        </Flex>
      </Flex>
      {badge}
      <Fold open={isExpanded}>
        <Box pl="3" pr="1" pt="1" style={{ borderLeft: '1px solid var(--olive-4)', marginLeft: 18 }}>
          {children}
        </Box>
      </Fold>
    </Box>
  );
}
