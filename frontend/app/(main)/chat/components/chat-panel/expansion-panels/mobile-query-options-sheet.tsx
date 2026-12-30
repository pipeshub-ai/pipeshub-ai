'use client';

import React, { useEffect, useMemo, useState } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { FilterPanelFooterExtras } from '@/config';
import { MobileBottomSheet } from '@/app/components/ui/mobile-bottom-sheet';
import { ICON_SIZES } from '@/lib/constants/icon-sizes';
import { useChatStore, ctxKeyFromAgent, getEffectiveModel } from '@/chat/store';
import type { AgentCapabilities, ModelOverride, QueryMode } from '@/chat/types';
import { CollectionsTab } from '@/chat/components/chat-panel/expansion-panels/connectors-collections/collections-tab';
import type { CollectionScopeSelection } from '@/chat/components/chat-panel/expansion-panels/connectors-collections/collections-tab';
import { AgentScopedResourcesPanel } from '@/chat/components/chat-panel/expansion-panels/agent-scoped-resources-panel';
import { UniversalAgentResourcesPanel } from '@/chat/components/chat-panel/expansion-panels/universal-agent-resources-panel';
import { ModelSelectorPanel } from '@/chat/components/chat-panel/expansion-panels/model-selector/model-selector-panel';
import { ComposerFiltersPanel } from '@/chat/components/composer-filters/composer-filters-popover';
import { useFiltersNav } from '@/chat/components/composer-filters/composer-filters-nav';
import { useComposerFilterCount } from '@/chat/components/composer-filters/use-composer-filters';

type ActivePanel =
  | 'root'
  | 'models'
  | 'connectors'
  | 'agent-resources'
  | 'project-resources'
  | 'universal-agent-resources'
  | 'filters';

interface MobileQueryOptionsSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Agent conversation — meatball menu only exposes model (no connectors row). */
  isAgentChat?: boolean;
  /**
   * A project's chat: its sources are the project's, as in the desktop panel. The org-wide pickers are not offered,
   * so nothing outside the project can be picked here.
   */
  isProjectChat?: boolean;
  /** Agent ID for filtering models to only those configured for the agent */
  agentId?: string | null;
  /**
   * The sources this composer's question is narrowed to, and where a change goes. Defaults to the chat's own filters.
   * The Collections and All records dock passes its own, so a pick there scopes only the question it sends.
   */
  selection?: CollectionScopeSelection;
  onSelectionChange?: (next: CollectionScopeSelection) => void;
  /** The switches this composer's question is sent with (`chatSwitches`). */
  switches?: AgentCapabilities;
  /** Offer "Answer only from" (not in web search or while regenerating). */
  showFilters?: boolean;
  /** Open straight on the filters, as a chip above the message box does. */
  initialPanel?: 'root' | 'filters';
}

/**
 * Mobile-only bottom sheet that houses query setting controls collapsed
 * behind the meatball (more_horiz) button in the chat toolbar.
 *
 * Navigation is state-driven: tapping a row slides into a sub-panel
 * (models, connectors, or agent strategy), and the back chevron returns
 * to the root list. All content renders inside a single MobileBottomSheet.
 */
/** The filters sheet may take most of the screen; its panel is the popover's height, or what the sheet has left under its header, whichever is less. */
const FILTERS_SHEET_HEIGHT = '85dvh';
const FILTERS_PANEL_HEIGHT = 'min(calc(var(--space-9) * 8), calc(85dvh - var(--space-9) - var(--space-6) - var(--space-3)))';

export function MobileQueryOptionsSheet({
  open,
  onOpenChange,
  isAgentChat = false,
  isProjectChat = false,
  agentId,
  selection: selectionProp,
  onSelectionChange,
  switches,
  showFilters = false,
  initialPanel = 'root',
}: MobileQueryOptionsSheetProps) {
  const [activePanel, setActivePanel] = useState<ActivePanel>('root');
  useEffect(() => {
    if (open) setActivePanel(initialPanel === 'filters' && showFilters ? 'filters' : 'root');
  }, [open, initialPanel, showFilters]);
  const { t } = useTranslation();
  const filtersDrilled = useFiltersNav((s) => s.stepBack !== null);

  const settings = useChatStore((s) => s.settings);
  const setChatFilters = useChatStore((s) => s.setFilters);
  const selection = selectionProp ?? settings.filters;
  const setFilters = onSelectionChange ?? setChatFilters;
  const setSelectedModelForCtx = useChatStore((s) => s.setSelectedModelForCtx);

  const modelCtxKey = ctxKeyFromAgent(agentId);
  const openedProjectId = useChatStore((s) => s.projectScope?.projectId ?? null);
  const displayModel = useMemo(
    () => getEffectiveModel(modelCtxKey),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- getEffectiveModel reads these from the store
    [modelCtxKey, openedProjectId, settings.newChatDefaultModel, settings.selectedModels, settings.defaultModels],
  );
  const handleModelSelect = (model: ModelOverride | null) =>
    setSelectedModelForCtx(modelCtxKey, model);

  const handleClose = () => {
    onOpenChange(false);
    // Reset to root after animation completes
    setTimeout(() => setActivePanel('root'), 300);
  };

  const handleBack = () => setActivePanel('root');

  // ── Panel titles ──
  const panelTitles: Record<ActivePanel, string> = {
    root: t('chat.queryOptions', { defaultValue: 'Query options' }),
    models: t('chat.models', { defaultValue: 'Models' }),
    connectors: t('chat.connectorsCollectionsTitle', { defaultValue: 'Connectors and Collections' }),
    'agent-resources': t('chat.agentResources.sheetTitle', {
      defaultValue: 'Connectors, collections & actions',
    }),
    'project-resources': t('chat.agentResources.sheetTitle', {
      defaultValue: 'Connectors, collections & actions',
    }),
    'universal-agent-resources': t('chat.agentResources.sheetTitle', {
      defaultValue: 'Connectors, collections & actions',
    }),
    filters: t('chat.composerFilters.title'),
  };

  return (
    <MobileBottomSheet
      open={open}
      onOpenChange={handleClose}
      title={panelTitles[activePanel]}
      // Drilled into a kind, the panel's own back (to the filters home) is the one back control; the sheet's returns to the options.
      onBack={activePanel !== 'root' && !(activePanel === 'filters' && filtersDrilled) ? handleBack : undefined}
      maxHeight={activePanel === 'filters' ? FILTERS_SHEET_HEIGHT : undefined}
    >
      {activePanel === 'root' && (
        <RootPanel
          queryMode={settings.queryMode}
          onNavigate={setActivePanel}
          isAgentChat={isAgentChat}
          isProjectChat={isProjectChat}
          showFilters={showFilters}
        />
      )}
      {activePanel === 'filters' && (
        // One height for every view, as the popover has, but never past the screen: the lists and the calendar scroll inside it and the footer stays on screen.
        <Flex direction="column" data-testid="mobile-composer-filters-box" style={{ height: FILTERS_PANEL_HEIGHT }}>
          <ComposerFiltersPanel agentKey={isAgentChat ? agentId : null} selection={selection} hideTitle bounded />
        </Flex>
      )}
      {activePanel === 'models' && (
        <ModelSelectorPanel
          selectedModel={displayModel}
          onModelSelect={handleModelSelect}
          hideHeader
          agentId={agentId}
          allowCompare
        />
      )}
      {activePanel === 'connectors' && (
        <>
          <CollectionsTab selection={selection} onSelectionChange={setFilters} />
          {/* The same footer the desktop filter panel draws, so a filter added there is reachable on a phone too. */}
          <FilterPanelFooterExtras selection={selection} onSelectionChange={setFilters} />
        </>
      )}
      {activePanel === 'agent-resources' && (
        <Flex
          direction="column"
          style={{ flex: 1, minHeight: 0, maxHeight: 'min(70vh, 520px)', overflow: 'hidden' }}
        >
          <AgentScopedResourcesPanel />
        </Flex>
      )}
      {activePanel === 'project-resources' && (
        <Flex
          direction="column"
          style={{ flex: 1, minHeight: 0, maxHeight: 'min(70vh, 520px)', overflow: 'hidden' }}
        >
          <AgentScopedResourcesPanel scope="project" />
        </Flex>
      )}
      {activePanel === 'universal-agent-resources' && (
        <Flex
          direction="column"
          style={{ flex: 1, minHeight: 0, maxHeight: 'min(70vh, 520px)', overflow: 'hidden' }}
        >
          <UniversalAgentResourcesPanel switches={switches} selection={selection} onSelectionChange={setFilters} />
        </Flex>
      )}
    </MobileBottomSheet>
  );
}

// ────────────────────────────────────────────────────────────────────────────
// Root panel
// ────────────────────────────────────────────────────────────────────────────

interface RootPanelProps {
  queryMode: QueryMode;
  onNavigate: (panel: ActivePanel) => void;
  isAgentChat?: boolean;
  isProjectChat?: boolean;
  showFilters?: boolean;
}

function RootPanel({ queryMode, onNavigate, isAgentChat, isProjectChat, showFilters }: RootPanelProps) {
  const { t } = useTranslation();
  const setCount = useComposerFilterCount();

  return (
    <Flex direction="column" gap="5">
      {/* Manage section */}
      <Flex direction="column" gap="3">
        <Text size="1" weight="medium" style={{ color: 'var(--gray-11)' }}>
          {t('chat.manage', { defaultValue: 'Manage' })}
        </Text>
        <Flex direction="column" gap="2">
          <ManageRow
            icon="memory"
            label={t('chat.models', { defaultValue: 'Models' })}
            onClick={() => onNavigate('models')}
          />
          {showFilters && (
            <ManageRow
              icon="tune"
              label={t('chat.composerFilters.button')}
              subtitle={setCount > 0 ? t('chat.composerFilters.setCount', { count: setCount }) : t('chat.composerFilters.title')}
              onClick={() => onNavigate('filters')}
              testId="mobile-composer-filters"
            />
          )}
          {isProjectChat && !isAgentChat ? (
            // Every mode but web search, as the desktop composer shows the project's panel (web search has no sources).
            queryMode !== 'web-search' ? (
              <ManageRow
                icon="apps"
                label={t('chat.agentResources.sheetTitle', {
                  defaultValue: 'Connectors, collections & actions',
                })}
                onClick={() => onNavigate('project-resources')}
                testId="mobile-project-resources"
              />
            ) : null
          ) : !isAgentChat && (queryMode !== 'web-search' && queryMode !== 'agent') ? (
            <ManageRow
              icon="hub"
              label={t('chat.connectorsCollectionsTitle', { defaultValue: 'Connectors and Collections' })}
              onClick={() => onNavigate('connectors')}
            />
          ) : !isAgentChat && queryMode === 'agent' ? (
            <ManageRow
              icon="apps"
              label={t('chat.agentResources.sheetTitle', {
                defaultValue: 'Connectors, collections & actions',
              })}
              onClick={() => onNavigate('universal-agent-resources')}
            />
          ) : isAgentChat ? (
            <ManageRow
              icon="apps"
              label={t('chat.agentResources.sheetTitle', {
                defaultValue: 'Connectors, collections & actions',
              })}
              onClick={() => onNavigate('agent-resources')}
            />
          ) : null}
        </Flex>
      </Flex>
    </Flex>
  );
}

// ────────────────────────────────────────────────────────────────────────────
// Manage row item
// ────────────────────────────────────────────────────────────────────────────

interface ManageRowProps {
  icon: string;
  label: string;
  subtitle?: string;
  onClick?: () => void;
  disabled?: boolean;
  testId?: string;
}

function ManageRow({ icon, label, subtitle, onClick, disabled, testId }: ManageRowProps) {
  const [isHovered, setIsHovered] = useState(false);
  return (
    <Flex
      align="center"
      justify="between"
      role="button"
      tabIndex={disabled ? -1 : 0}
      aria-disabled={disabled || undefined}
      data-testid={testId}
      onClick={disabled ? undefined : onClick}
      onKeyDown={(e) => {
        if (disabled || (e.key !== 'Enter' && e.key !== ' ')) return;
        e.preventDefault();
        onClick?.();
      }}
      onMouseEnter={() => setIsHovered(true)}
      onMouseLeave={() => setIsHovered(false)}
      style={{
        padding: 'var(--space-3) var(--space-4)',
        minHeight: 44,
        boxSizing: 'border-box',
        borderRadius: 'var(--radius-1)',
        border: '1px solid var(--olive-3)',
        backgroundColor: isHovered && !disabled ? 'var(--olive-3)' : 'var(--olive-2)',
        cursor: disabled ? 'default' : 'pointer',
        opacity: disabled ? 0.5 : 1,
        transition: 'background-color 0.12s ease',
      }}
    >
      <Flex align="center" gap="3">
        <MaterialIcon name={icon} size={ICON_SIZES.PRIMARY} color="var(--gray-11)" />
        <Flex direction="column" gap="0">
          <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {label}
          </Text>
          {subtitle && (
            <Text size="1" style={{ color: 'var(--gray-11)' }}>
              {subtitle}
            </Text>
          )}
        </Flex>
      </Flex>
      <MaterialIcon name="chevron_right" size={ICON_SIZES.PRIMARY} color="var(--gray-11)" />
    </Flex>
  );
}
