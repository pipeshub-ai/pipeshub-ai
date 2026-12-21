'use client';

import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { KnowledgeTreeRoot } from '@/chat/components/chat-panel/expansion-panels/connectors-collections/knowledge-tree';
import { ChatApi, type KnowledgeBaseForChat } from '@/chat/api';
import { useChatStore } from '@/chat/store';
import type { AppliedFilterNode, AppliedFilters, ChatKnowledgeFilters } from '@/chat/types';
import type { ProjectKnowledgeScope } from '@/chat/project-types';
import { CONNECTOR_ICONS } from '@/app/components/ui/ConnectorIcon';

const CONNECTORS_PAGE_LIMIT = 100;
const CONNECTORS_MAX_PAGES = 10;

interface ConnectorRow {
  id: string;
  name: string;
  nodeType: string;
  connector: string;
}

function isCollectionOrigin(item: KnowledgeBaseForChat): boolean {
  return (item.origin ?? '').toString().trim().toUpperCase() === 'COLLECTION';
}

/**
 * A connector row's name and icon key. Some connectors name their instance
 * after a raw URL (RSS, web) and some rows arrive without a `connector`, which
 * left a generic icon; fall back to the sub-type, then to the name itself.
 */
export function connectorRowDisplay(item: Pick<KnowledgeBaseForChat, 'name' | 'connector' | 'subType'>): {
  name: string;
  connector: string;
} {
  const rawName = (item.name ?? '').trim();
  let connector = (item.connector ?? '').trim() || (item.subType ?? '').trim();
  // Only a name that is exactly a connector's ("Zendesk"): a fuzzy match would give "Acme docs" a Google Docs icon.
  if (!connector && rawName.toLowerCase().replace(/[_\s]+/g, '-') in CONNECTOR_ICONS) connector = rawName;
  let name = rawName;
  if (/^https?:\/\//i.test(rawName)) {
    try {
      const url = new URL(rawName);
      const path = url.pathname.replace(/\/+$/, '');
      name = `${url.hostname.replace(/^www\./, '')}${path}`;
    } catch {
      // Not a parseable URL after all; keep the name as given.
    }
  }
  return { name: name || rawName, connector };
}

const BELOW_APPS = { recordGroups: 'recordGroup', records: 'folder' } as const;

/**
 * The name a saved source shows here. The server sends a name only for a source the person can open; one it says
 * they can't open is listed (so an editor can still remove it) under the shared label, and one it could not check
 * shows as loading, as in the composer: never an id or a blank.
 */
function useShownName(): (saved: AppliedFilterNode | undefined) => string {
  const { t } = useTranslation();
  return useCallback(
    (saved) =>
      saved?.name ||
      (saved?.unavailable
        ? t('chat.sourceUnavailable', { defaultValue: "A source you can't open" })
        : t('chat.sourceLoading', { defaultValue: 'Loading…' })),
    [t],
  );
}

interface ConnectorsCardProps {
  knowledgeScope: ProjectKnowledgeScope | undefined;
  appliedFilters: AppliedFilters | undefined;
  canEdit: boolean;
  onChange: (patch: { knowledgeScope: ProjectKnowledgeScope; appliedFilters: AppliedFilters }) => void;
}

/**
 * Project connectors picker — hub roots from
 * `GET /api/v1/knowledgeBase/knowledge-hub/nodes`, excluding Collection-origin
 * rows (those live under Files / `knowledgeScope.kb`). A connector is ticked
 * as a whole (`knowledgeScope.apps`) or opened to tick record groups, folders
 * and records inside it (`knowledgeScope.recordGroups` / `.records`); chats in
 * the project search only what is ticked.
 */
export function ConnectorsCard({ knowledgeScope, appliedFilters, canEdit, onChange }: ConnectorsCardProps) {
  const { t } = useTranslation();
  const [connectors, setConnectors] = useState<ConnectorRow[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [loadError, setLoadError] = useState(false);

  useEffect(() => {
    let cancelled = false;
    async function load() {
      setIsLoading(true);
      setLoadError(false);
      try {
        const seen = new Set<string>();
        const rows: ConnectorRow[] = [];
        // The listing pages by cursor, not by number: `nextCursor` is null at
        // the end of the result, and it is the only thing that resumes at the
        // right place — a page number names a position inside one ordering.
        let cursor: string | null = null;
        for (let page = 0; page < CONNECTORS_MAX_PAGES; page += 1) {
          const res = await ChatApi.listCollectionsForChat({
            cursor,
            limit: CONNECTORS_PAGE_LIMIT,
          });
          for (const item of res.knowledgeBases) {
            if (seen.has(item.id) || isCollectionOrigin(item)) continue;
            seen.add(item.id);
            const display = connectorRowDisplay(item);
            rows.push({
              id: item.id,
              name: display.name,
              nodeType: item.nodeType || 'app',
              connector: display.connector,
            });
          }
          cursor = res.nextCursor;
          if (!cursor) break;
        }
        if (!cancelled) setConnectors(rows);
      } catch {
        if (!cancelled) setLoadError(true);
      } finally {
        if (!cancelled) setIsLoading(false);
      }
    }
    void load();
    return () => {
      cancelled = true;
    };
  }, []);

  const metaCache = useChatStore((s) => s.collectionMetaCache);
  const shownName = useShownName();
  const catalogById = useMemo(() => new Map(connectors.map((c) => [c.id, c])), [connectors]);

  // Collections are not picked here; the project's own are kept as they are.
  // Record groups and records belonging to collections (connector === 'KB') are excluded.
  const selection = useMemo<ChatKnowledgeFilters>(
    () => ({
      apps: knowledgeScope?.apps ?? [],
      kb: [],
      recordGroups: (knowledgeScope?.recordGroups ?? []).filter((id) => {
        const node = appliedFilters?.recordGroups?.find((n) => n.id === id);
        return node?.connector !== 'KB';
      }),
      records: (knowledgeScope?.records ?? []).filter((id) => {
        const node = appliedFilters?.records?.find((n) => n.id === id);
        return node?.connector !== 'KB';
      }),
    }),
    [knowledgeScope, appliedFilters],
  );

  /**
   * What the project already lists below app level and this session has not
   * placed in a connector's tree yet: shown as rows of their own, so a saved
   * limit is visible without opening every connector.
   * Nodes belonging to collections (connector === 'KB') are excluded so they do
   * not appear in the Connectors card.
   */
  const savedNodes = useMemo(
    () =>
      (['recordGroups', 'records'] as const).flatMap((key) =>
        (knowledgeScope?.[key] ?? [])
          .filter((id) => !metaCache[id]?.ancestorIds)
          .map((id) => {
            const saved = appliedFilters?.[key]?.find((node) => node.id === id);
            return { id, saved };
          })
          .filter(({ saved }) => saved?.connector !== 'KB')
          .map(({ id, saved }) => ({
            id,
            name: saved?.name ?? '',
            label: shownName(saved),
            nodeType: saved?.nodeType || BELOW_APPS[key],
            connector: saved?.connector ?? '',
          })),
      ),
    [knowledgeScope, appliedFilters, metaCache, shownName],
  );

  /** The project's own connectors the person can't open: not in their list, so listed here to be seen and removed. */
  const closedRoots = useMemo(
    () =>
      (knowledgeScope?.apps ?? [])
        .map((id) => appliedFilters?.apps?.find((node) => node.id === id))
        .filter((node): node is AppliedFilterNode => Boolean(node?.unavailable) && !catalogById.has(node!.id))
        .map((node) => ({ id: node.id, name: node.name, label: shownName(node), nodeType: node.nodeType || 'app', connector: node.connector || '' })),
    [knowledgeScope, appliedFilters, catalogById, shownName],
  );

  const persist = useCallback(
    (next: ChatKnowledgeFilters) => {
      const picked = useChatStore.getState().collectionMetaCache;
      const saved = new Map(
        (['apps', 'recordGroups', 'records'] as const).flatMap((key) =>
          (appliedFilters?.[key] ?? []).map((node) => [node.id, node] as const),
        ),
      );
      const nodeOf = (id: string, fallbackType: string): AppliedFilterNode => {
        const row = catalogById.get(id) ?? picked[id];
        if (row) return { id, name: row.name, nodeType: row.nodeType, connector: row.connector };
        return saved.get(id) ?? { id, name: id, nodeType: fallbackType, connector: '' };
      };

      // Preserve every collection-owned ID (connector === 'KB')
      const isCollectionNode = (node: AppliedFilterNode | undefined) => node?.connector === 'KB';

      const preservedRecordGroups = (knowledgeScope?.recordGroups ?? []).filter((id) => {
        const node = appliedFilters?.recordGroups?.find((n) => n.id === id);
        return isCollectionNode(node);
      });
      const preservedRecords = (knowledgeScope?.records ?? []).filter((id) => {
        const node = appliedFilters?.records?.find((n) => n.id === id);
        return isCollectionNode(node);
      });

      const preservedFilterRecordGroups = (appliedFilters?.recordGroups ?? []).filter(
        (node) => isCollectionNode(node),
      );
      const preservedFilterRecords = (appliedFilters?.records ?? []).filter(
        (node) => isCollectionNode(node),
      );

      const connectorRecordGroups = next.recordGroups ?? [];
      const connectorRecords = next.records ?? [];

      const mergedRecordGroups = Array.from(new Set([...connectorRecordGroups, ...preservedRecordGroups]));
      const mergedRecords = Array.from(new Set([...connectorRecords, ...preservedRecords]));

      const connectorFilterRecordGroups = connectorRecordGroups.map((id) => nodeOf(id, BELOW_APPS.recordGroups));
      const connectorFilterRecords = connectorRecords.map((id) => nodeOf(id, BELOW_APPS.records));

      onChange({
        knowledgeScope: {
          apps: next.apps,
          kb: knowledgeScope?.kb ?? [],
          recordGroups: mergedRecordGroups,
          records: mergedRecords,
        },
        appliedFilters: {
          apps: next.apps.map((id) => nodeOf(id, 'app')),
          kb: appliedFilters?.kb ?? [],
          recordGroups: [...preservedFilterRecordGroups, ...connectorFilterRecordGroups],
          records: [...preservedFilterRecords, ...connectorFilterRecords],
        },
      });
    },
    [appliedFilters, catalogById, knowledgeScope, onChange],
  );

  if (isLoading) {
    return (
      <Text size="2" style={{ color: 'var(--slate-11)' }}>
        {t('common.loading', { defaultValue: 'Loading…' })}
      </Text>
    );
  }
  if (loadError) {
    return (
      <Text size="2" style={{ color: '#ef4444' }}>
        {t('chat.projects.workspace.failedToLoadConnectors', {
          defaultValue: 'Failed to load connectors',
        })}
      </Text>
    );
  }
  if (connectors.length === 0 && savedNodes.length === 0 && closedRoots.length === 0) {
    return (
      <Text size="2" style={{ color: 'var(--slate-11)' }}>
        {t('chat.projects.workspace.noConnectorsAvailable', {
          defaultValue: 'No connectors to add yet.',
        })}
      </Text>
    );
  }

  return (
    <Flex direction="column" gap="1">
      <Text size="1" style={{ color: 'var(--slate-11)', marginBottom: 'var(--space-1)' }}>
        {t('chat.projects.workspace.connectorsSubtitle', {
          defaultValue: 'Chats in this project search only these connectors.',
        })}
      </Text>
      {/* An expanded tree is long and its rows outgrow the 300px column: the tree keeps a
          fixed height and scrolls inside it, so the setup panel below stays in place. */}
      <Flex
        direction="column"
        gap="1"
        style={{
          minHeight: 160,
          maxHeight: 360,
          overflow: 'auto',
          paddingBottom: 'var(--space-1)',
        }}
      >
        {closedRoots.map((node) => (
          <KnowledgeTreeRoot
            key={node.id}
            node={{ ...node, hasChildren: false, ancestorIds: [] }}
            filters={selection}
            onSelectionChange={persist}
            readOnly={!canEdit}
          />
        ))}
        {savedNodes.map((node) => (
          <KnowledgeTreeRoot
            key={node.id}
            node={{ ...node, hasChildren: true, ancestorIds: [] }}
            filters={selection}
            onSelectionChange={persist}
            readOnly={!canEdit}
          />
        ))}
        {connectors.map((row) => (
          <KnowledgeTreeRoot
            key={row.id}
            node={{
              id: row.id,
              name: row.name,
              nodeType: 'app',
              connector: row.connector,
              hasChildren: true,
              ancestorIds: [],
            }}
            filters={selection}
            onSelectionChange={persist}
            readOnly={!canEdit}
          />
        ))}
      </Flex>
    </Flex>
  );
}
