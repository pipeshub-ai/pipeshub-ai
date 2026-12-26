'use client';

import { useEffect, useMemo } from 'react';
import useSWR, { type SWRResponse } from 'swr';
import { SWR_NS, SWR_POLICY } from '@/lib/api/swr-cache';
import { ToolsetsApi, MAX_TOOLSETS_LIST_LIMIT, type BuilderSidebarToolset } from '@/app/(main)/toolsets/api';
import { McpServersApi } from '@/app/(main)/workspace/mcp-servers/api';
import type { McpMyServerEntry } from '@/app/(main)/workspace/mcp-servers/types';
import { useFeatureFlagsStore, selectActionsEnabled, selectMcpEnabled } from '@/lib/store/feature-flags-store';
import { useChatStore, type ProjectChatScope } from '@/chat/store';
import { HIDDEN_NODE_TYPE, type ProjectDetail } from '@/chat/project-types';
import { checkedSince } from '@/chat/project-api';
import { useNodePlaces } from '@/app/(main)/chat/components/chat-panel/expansion-panels/connectors-collections/knowledge-tree';
import {
  bareToolFullName,
  buildCatalogMcpGroups,
  buildCatalogToolGroups,
  restrictGroupsToBareNames,
  type CatalogToolGroupRow,
} from '@/chat/tool-groups';

export interface ToolCatalog {
  toolGroups: CatalogToolGroupRow[];
  mcpGroups: CatalogToolGroupRow[];
}

const EMPTY_CATALOG: ToolCatalog = { toolGroups: [], mcpGroups: [] };

type ToolCatalogKey = readonly [typeof SWR_NS.myToolCatalog, { mcpEnabled: boolean; actionsEnabled: boolean }];

/** The caller's authenticated toolsets + MCP servers. Not cached here: read it through `useToolCatalog`. */
export async function fetchToolCatalog(mcpEnabled: boolean, actionsEnabled: boolean, quiet = false): Promise<ToolCatalog> {
  // With Actions (or MCP) off its API answers 403, which would lose the other half too.
  const [toolsetsRes, mcpRes] = await Promise.all([
    actionsEnabled
      ? ToolsetsApi.getAllMyToolsets({ limitPerPage: MAX_TOOLSETS_LIST_LIMIT, authStatus: 'authenticated', quiet })
      : Promise.resolve({ toolsets: [] as BuilderSidebarToolset[] }),
    mcpEnabled ? McpServersApi.getMyMcpServers(true, { quiet }) : Promise.resolve({ instances: [] as McpMyServerEntry[] }),
  ]);
  const authenticatedMcp = (mcpRes.instances || []).filter((e) => e.isAuthenticated);
  return {
    toolGroups: buildCatalogToolGroups(toolsetsRes.toolsets),
    mcpGroups: buildCatalogMcpGroups(authenticatedMcp),
  };
}

/**
 * The tool catalog shared by the project settings picker and the project composer: one request
 * for both, reused for five minutes, so opening a project and then its chat is one round trip.
 * `quiet`: for a line that is only left out when the request fails, so the failure raises no toast.
 */
export function useToolCatalog(mcpEnabled: boolean, enabled = true, quiet = false): SWRResponse<ToolCatalog> {
  const actionsEnabled = useFeatureFlagsStore(selectActionsEnabled);
  const key: ToolCatalogKey | null = enabled ? [SWR_NS.myToolCatalog, { mcpEnabled, actionsEnabled }] : null;
  return useSWR(
    key,
    ([, params]: ToolCatalogKey) => fetchToolCatalog(params.mcpEnabled, params.actionsEnabled, quiet),
    SWR_POLICY.list5m,
  );
}

const BELOW_APPS = { recordGroups: 'recordGroup', records: 'folder' } as const;

/**
 * The project's sources saved without a name (a project saved through the API may give only ids), each with the type
 * its place lookup needs. Their names are learnt from that lookup, never shown as ids.
 */
export function unnamedProjectSources(project: ProjectDetail | null): Array<{ id: string; nodeType: string }> {
  if (!project) return [];
  const scope = project.knowledgeScope;
  // A stand-in for one the person can't open is not looked up: its id names nothing.
  const named = (key: 'apps' | 'kb' | 'recordGroups' | 'records', id: string) => {
    const node = project.appliedFilters?.[key]?.find((n) => n.id === id);
    return Boolean(node?.name || node?.unavailable || node?.nodeType === HIDDEN_NODE_TYPE);
  };
  return [
    ...(['apps', 'kb'] as const).flatMap((key) => (scope?.[key] ?? []).filter((id) => !named(key, id)).map((id) => ({ id, nodeType: 'app' }))),
    ...(['recordGroups', 'records'] as const).flatMap((key) =>
      (scope?.[key] ?? []).filter((id) => !named(key, id)).map((id) => ({ id, nodeType: BELOW_APPS[key] }))
    ),
  ];
}

/**
 * Pure projection of a project's settings onto the composer allow-list. `learnt` names the sources saved without a
 * name, from their place lookup; a source with neither has an empty name, never its id.
 */
export function buildProjectChatScope(
  project: ProjectDetail,
  catalog: ToolCatalog,
  learnt: Readonly<Record<string, string>> = {}
): ProjectChatScope {
  const apps = project.knowledgeScope?.apps ?? [];
  const kb = project.knowledgeScope?.kb ?? [];
  const appliedApps = project.appliedFilters?.apps ?? [];
  const appliedKb = project.appliedFilters?.kb ?? [];
  // A source the server says the person can't open has no name, whatever was learnt for it.
  const nameOf = (node: { name?: string; unavailable?: boolean } | undefined, id: string) =>
    node?.unavailable ? '' : node?.name || learnt[id] || '';
  const closed = (node: { unavailable?: boolean } | undefined) => (node?.unavailable ? { unavailable: true } : {});

  const connectors: ProjectChatScope['connectors'] = apps.map((id) => {
    const node = appliedApps.find((n) => n.id === id);
    return { id, label: nameOf(node, id), connectorKind: node?.connector ?? '', ...closed(node) };
  });
  const knowledgeCollectionRows: ProjectChatScope['knowledgeCollectionRows'] = kb.map((id) => {
    const node = appliedKb.find((n) => n.id === id);
    return { id, name: nameOf(node, id), sourceType: node?.connector || undefined, ...closed(node) };
  });
  // A record group, folder or record the project lists is a row of its own,
  // beside the connectors or the collections it belongs to.
  for (const key of ['recordGroups', 'records'] as const) {
    for (const id of project.knowledgeScope?.[key] ?? []) {
      const node = project.appliedFilters?.[key]?.find((n) => n.id === id);
      const name = nameOf(node, id);
      const nodeType = node?.nodeType || BELOW_APPS[key];
      const kind = (node?.connector ?? '').trim();
      // A project stores the connector type of each node, not the connector it came from.
      const source = kind ? { id: `kind:${kind.toUpperCase()}`, label: '', kind } : undefined;
      if (kind.toUpperCase() === 'KB') {
        knowledgeCollectionRows.push({ id, name, sourceType: 'KB', nodeType, source, ...closed(node) });
      } else {
        connectors.push({ id, label: name, connectorKind: kind, nodeType, source, ...closed(node) });
      }
    }
  }

  const allowedBare = new Set((project.tools ?? []).map(bareToolFullName));
  const toolGroups = restrictGroupsToBareNames(catalog.toolGroups, allowedBare);
  const mcpGroups = restrictGroupsToBareNames(catalog.mcpGroups, allowedBare);

  return {
    projectId: project._id,
    connectors,
    knowledgeCollectionRows,
    knowledgeDefaults: {
      apps,
      kb,
      ...(project.knowledgeScope?.recordGroups?.length ? { recordGroups: project.knowledgeScope.recordGroups } : {}),
      ...(project.knowledgeScope?.records?.length ? { records: project.knowledgeScope.records } : {}),
    },
    linkedKnowledgeBaseId: project.linkedKnowledgeBaseId ?? null,
    toolGroups,
    mcpGroups,
    toolCatalogFullNames: [...toolGroups, ...mcpGroups].flatMap((g) => g.fullNames),
  };
}

/**
 * Keeps `useChatStore().projectScope` in sync with `project`. Re-runs whenever the project
 * object changes (settings edits, refetch), so the composer reflects new connectors/tools
 * without a reload. Clears the scope when `project` is null or on unmount.
 */
export function useProjectScopeHydration(project: ProjectDetail | null): void {
  const mcpEnabled = useFeatureFlagsStore(selectMcpEnabled);
  // Plain chat (no project) has no tool allow-list to build, so it asks for nothing.
  const { data: catalog } = useToolCatalog(mcpEnabled, project != null);
  const setProjectScope = useChatStore((s) => s.setProjectScope);
  // A source saved without a name is named from its place lookup, as the @ menu learns it. A refused lookup names
  // nothing: the source shows as one you can't open.
  const unnamed = useMemo(() => unnamedProjectSources(project), [project]);
  useNodePlaces(unnamed);
  const learntKey = useChatStore((s) =>
    unnamed
      .map(({ id }) => {
        const meta = s.collectionMetaCache[id];
        return meta?.ancestorIds && !meta.unavailable && meta.name ? `${id}\u0000${meta.name}` : '';
      })
      .filter(Boolean)
      .join('\u0001')
  );

  useEffect(() => {
    const learnt = Object.fromEntries(learntKey ? learntKey.split('\u0001').map((pair) => pair.split('\u0000')) : []);
    // Connectors/collections need no fetch, so they show at once; tools fill in when the
    // catalog arrives and stay empty if it fails.
    if (!project) {
      setProjectScope(null);
      return;
    }
    setProjectScope(buildProjectChatScope(project, catalog ?? EMPTY_CATALOG, learnt), {
      checkedSince: checkedSince(project),
    });
  }, [project, catalog, learntKey, setProjectScope]);

  useEffect(() => () => setProjectScope(null), [setProjectScope]);
}
