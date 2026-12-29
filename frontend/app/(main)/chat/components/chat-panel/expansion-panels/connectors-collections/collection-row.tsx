'use client';

import React from 'react';
import { KnowledgeItemIcon } from '@/app/components/ui/knowledge-item-icon';
import { ConnectorIcon, resolveConnectorType } from '@/app/components/ui/ConnectorIcon';
import { ThemeableAssetIcon, themeableAssetIconPresets } from '@/app/components/ui/themeable-asset-icon';
import { AGENT_KNOWLEDGE_FALLBACK_ICON } from '@/app/(main)/agents/agent-builder/display-utils';

/** Leading icon for a collection / KB / connector row (also used on hub roots in collections-tab). */
export function CollectionLeadingIcon({ sourceType, size = 20 }: { sourceType?: string; size?: number }) {
  if (!sourceType?.trim()) {
    return <KnowledgeItemIcon kind="collection" size={size} />;
  }
  const normalized = sourceType.trim();
  if (normalized.toUpperCase() === 'KB') {
    return (
      <ThemeableAssetIcon
        src={AGENT_KNOWLEDGE_FALLBACK_ICON}
        size={size}
        {...themeableAssetIconPresets.agentBuilderCategoryRow}
      />
    );
  }
  return <ConnectorIcon type={resolveConnectorType(normalized)} size={size} />;
}
