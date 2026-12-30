'use client';

import React, { useMemo } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { KbNodeNameIcon } from '@/app/(main)/knowledge-base/utils/kb-node-name-icon';
import type { NodeType } from '@/app/(main)/knowledge-base/types';
import type { AppliedFilterNode, AppliedFilters as AppliedFiltersData } from '../types';
import { useTranslation } from 'react-i18next';
import { BELOW_APP_KEYS, selectedNodeKind, type SelectedNodeKind } from '../utils/tree-selection';
import { composerFilterCount, fromAppliedFilters } from '../stores/composer-filters-store';
import { SentComposerFilters } from './composer-filters/composer-filters-row';
import { useChatStore } from '../store';

interface ResolvedFilterNode {
  id: string;
  name: string;
  kind: SelectedNodeKind;
  /** The node as saved with the message: its type, connector and file type pick the icon. */
  node: AppliedFilterNode;
}

/** A filter saved before its node type was kept: the kind it was listed under stands in. */
function iconNodeType(item: ResolvedFilterNode): NodeType {
  if (item.node.nodeType) return item.node.nodeType as NodeType;
  if (item.kind === 'connector' || item.kind === 'collection') return 'app';
  return item.kind === 'folder' ? 'folder' : 'record';
}

interface AppliedFiltersProps {
  appliedFilters: AppliedFiltersData;
  /** Opens a chip: a file in the preview panel, a folder, collection or connector in its details panel. */
  onOpenNode?: (node: AppliedFilterNode) => void;
}

function toResolvedNodes(
  data: AppliedFiltersData,
  aloneLabel: (name: string) => string,
  nameOf: (item: AppliedFilterNode) => string
): ResolvedFilterNode[] {
  const nodes: ResolvedFilterNode[] = [];
  for (const item of data.apps ?? []) {
    nodes.push({ id: item.id, name: nameOf(item), kind: item.nodeType === 'app' ? 'connector' : 'collection', node: item });
  }
  // `kb` holds collections only: an agent's own may be stored with its record group's type, which draws a folder.
  for (const item of data.kb ?? []) {
    nodes.push({ id: item.id, name: nameOf(item), kind: 'collection', node: { ...item, nodeType: 'app', connector: 'KB' } });
  }
  for (const bucket of BELOW_APP_KEYS) {
    for (const item of data[bucket] ?? []) {
      nodes.push({
        id: item.id,
        name: bucket === 'recordsExact' ? aloneLabel(nameOf(item)) : nameOf(item),
        kind: selectedNodeKind(bucket, item.nodeType),
        node: item,
      });
    }
  }
  return nodes;
}

export function AppliedFilters({ appliedFilters, onOpenNode }: AppliedFiltersProps) {
  const { t } = useTranslation();
  const knownNames = useChatStore((s) => s.collectionNamesCache);
  const connectors = useChatStore((s) => s.agentChatConnectors);
  const resolvedNodes = useMemo(() => {
    // A scope an API caller sent is stored by id alone: the name this session knows, else the id.
    const nameOf = (item: AppliedFilterNode) =>
      item.name || knownNames[item.id] || connectors.find((c) => c.id === item.id)?.label || item.id;
    return toResolvedNodes(appliedFilters, (name) => t('chat.selectedAlone', { name }), nameOf);
  }, [appliedFilters, t, knownNames, connectors]);

  const composer = useMemo(() => fromAppliedFilters(appliedFilters), [appliedFilters]);
  const hasComposer = composerFilterCount(composer) > 0;

  if (resolvedNodes.length === 0 && !hasComposer) return null;

  return (
    <Flex align="center" gap="2" wrap="wrap" style={{ marginTop: 'var(--space-2)' }}>
      {resolvedNodes.map((node) => {
        // Filters saved before node types were kept fall back to the kind they were listed under.
        const open = onOpenNode ? () => onOpenNode({ ...node.node, nodeType: iconNodeType(node) }) : undefined;
        return (
        <Flex
          key={node.id}
          align="center"
          gap="1"
          {...(open && {
            role: 'button',
            tabIndex: 0,
            title: node.name,
            className: 'chat-file-chip',
            onClick: open,
            onKeyDown: (e: React.KeyboardEvent) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                open();
              }
            },
          })}
          style={{
            backgroundColor: 'var(--gray-a2)',
            border: '1px solid var(--border-default)',
            borderRadius: 'var(--radius-2)',
            // Even 6px from the border to the icon on every side.
            padding: '4px 5px',
            maxWidth: '180px',
            flexShrink: 0,
          }}
        >
          <KbNodeNameIcon
            isKnowledgeHub
            nodeType={iconNodeType(node)}
            connector={node.node.connector || null}
            extension={node.node.extension}
            mimeType={node.node.mimeType}
            name={node.node.name}
            size={14}
          />
          <Text
            size="1"
            style={{
              color: 'var(--text-secondary)',
              whiteSpace: 'nowrap',
              overflow: 'hidden',
              textOverflow: 'ellipsis',
            }}
          >
            {node.name}
          </Text>
        </Flex>
        );
      })}
      {hasComposer && <SentComposerFilters filters={composer} />}
    </Flex>
  );
}
