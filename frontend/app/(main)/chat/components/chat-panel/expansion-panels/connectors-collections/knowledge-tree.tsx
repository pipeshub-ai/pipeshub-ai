'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Box, Checkbox, Flex, Text, Tooltip } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { useDeferredLoading } from '@/app/components/ui/use-deferred-loading';
import { KnowledgeHubApi } from '@/app/(main)/knowledge-base/api';
import { useKnowledgeHubViewer } from '@/app/(main)/knowledge-base/knowledge-hub-viewer';
import { KB_MIN_SEARCH_QUERY_LENGTH } from '@/app/(main)/knowledge-base/utils';
import type { KnowledgeHubNode, NodeType } from '@/app/(main)/knowledge-base/types';
import { KbNodeNameIcon } from '@/app/(main)/knowledge-base/utils/kb-node-name-icon';
import { useChatStore } from '@/chat/store';
import { HIDDEN_NODE_TYPE, isHiddenSource } from '@/chat/project-types';
import type { ChatKnowledgeFilters, CollectionMeta } from '@/chat/types';
import { BELOW_APP_KEYS, bucketFor, checkStateOf, selectedIds, toggleNode } from '@/chat/utils/tree-selection';
import { useRecordPickLockOf } from '@/chat/utils/record-pick-lock-of';
import { CollectionLeadingIcon } from './collection-row';
import { onSessionEnd } from '@/lib/api/session-cache';
import { useAuthStore } from '@/config';
import { checkSources } from '@/chat/utils/check-sources';
import { getCurrentUserId } from '@/chat/utils/current-user-id';

const CHILDREN_PAGE_SIZE = 20;
const INDENT_PER_LEVEL_PX = 16;
/**
 * A row never squeezes its name below this: deep rows get wider than the pane
 * instead, and the list scrolls sideways (the project settings column is 300px).
 */
const NAME_MIN_PX = 120;
const CHEVRON_BOX_PX = 24;

/** A node of the picker tree: what is listed, and where it sits. */
export interface KnowledgeTreeNode {
  id: string;
  name: string;
  nodeType: string;
  connector?: string | null;
  hasChildren?: boolean;
  /** Ids of the nodes above it, root first. */
  ancestorIds: string[];
  /** See `SelectableNode.bucket`. */
  bucket?: 'kb';
  mimeType?: string | null;
  extension?: string | null;
  /** Set on a search result whose ancestors are not known yet: `ancestorIds` is then empty. */
  placeUnknown?: boolean;
  /** Shown after the name, e.g. where a search result sits. */
  subtitle?: string;
  /** Shown in place of an empty or unchecked `name` ("Loading…"); never cached or saved as the name. */
  label?: string;
}

interface TreeSelectionProps {
  filters: ChatKnowledgeFilters;
  onSelectionChange: (next: ChatKnowledgeFilters) => void;
  /** Shows the selection without letting it be changed. */
  readOnly?: boolean;
}

// ── Checkbox with the three states a node can be in ──

/**
 * The checkbox of a tree node. A node under a selected one is shown checked
 * and locked: its parent already includes it.
 */
export function useNodeSelection(
  node: KnowledgeTreeNode,
  { filters, onSelectionChange, readOnly = false }: TreeSelectionProps
) {
  const metaCache = useChatStore((s) => s.collectionMetaCache);
  const setCollectionMetaCache = useChatStore((s) => s.setCollectionMetaCache);
  const setCollectionNamesCache = useChatStore((s) => s.setCollectionNamesCache);
  const ancestorsOf = useCallback((id: string) => metaCache[id]?.ancestorIds, [metaCache]);

  const state = checkStateOf(filters, node, ancestorsOf);
  const selected = new Set(selectedIds(filters));
  const includedById = state === 'inherited' ? node.ancestorIds.find((id) => selected.has(id)) : undefined;

  const remember = useCallback(() => {
    setCollectionNamesCache({ [node.id]: node.name });
    setCollectionMetaCache({
      [node.id]: {
        name: node.name,
        nodeType: node.nodeType,
        connector: node.connector ?? '',
        extension: node.extension,
        mimeType: node.mimeType,
        // An unplaced search result must not be recorded as a root: leaving the
        // place out lets the place lookup fill it in.
        ancestorIds: node.placeUnknown
          ? useChatStore.getState().collectionMetaCache[node.id]?.ancestorIds
          : node.ancestorIds,
      },
    });
  }, [node.id, node.name, node.nodeType, node.connector, node.extension, node.mimeType, node.ancestorIds, node.placeUnknown, setCollectionMetaCache, setCollectionNamesCache]);

  // A selection restored from an earlier message comes without its place in
  // the tree; its row supplies it, so the nodes above it show as partly selected.
  const rowSuppliesPlace =
    state === 'checked' && !node.placeUnknown && node.ancestorIds.length > 0 && !metaCache[node.id]?.ancestorIds;
  useEffect(() => {
    if (rowSuppliesPlace) remember();
  }, [rowSuppliesPlace, remember]);

  // Until a search result's place is known, a ticked node above it would not
  // show it as included, so ticking it could select it twice.
  const pickLock = useRecordPickLockOf();
  // Files and folders are picked as records; a build's own filter may not combine with that. A pick already made stays removable.
  // A folder with a pick under it (partly selected) is locked too: ticking it would swap that pick for a new one on the folder.
  const pickLocked =
    pickLock !== null && bucketFor(node.nodeType) === 'records' && (state === 'unchecked' || state === 'indeterminate');
  const locked = readOnly || state === 'inherited' || Boolean(node.placeUnknown) || pickLocked;
  const toggle = useCallback(() => {
    if (locked) return;
    // Marked as one you can't open, yet listed: access may be back, so it is asked again.
    if (state !== 'checked' && useChatStore.getState().collectionMetaCache[node.id]?.unavailable) {
      void checkSources({ [bucketFor(node.nodeType)]: [node.id] });
    }
    remember();
    onSelectionChange(toggleNode(filters, node, ancestorsOf));
  }, [locked, state, node, filters, ancestorsOf, onSelectionChange, remember]);

  return {
    state,
    locked,
    /** Why a file or folder cannot be picked now, when that is the reason it is locked. */
    pickLockReason: pickLocked ? pickLock : null,
    toggle,
    /** Name of the selected ancestor that includes this node, when it is locked. */
    includedByName: includedById ? (metaCache[includedById]?.name ?? '') : '',
  };
}

export function NodeCheckbox({
  name,
  description,
  selection,
  inOption = false,
}: {
  name: string;
  /** Where the node sits, so two nodes of one name can be told apart. */
  description?: string;
  selection: ReturnType<typeof useNodeSelection>;
  /**
   * The box sits in a listbox option, which may hold no focusable control (axe nested-interactive). It is then inert, so
   * a click passes to the span around it, which ticks; the list's own tick key ticks from the keyboard.
   */
  inOption?: boolean;
}) {
  const { t } = useTranslation();
  const { state, locked, toggle, includedByName, pickLockReason } = selection;
  const checkbox = (
    <span
      style={{ display: 'flex', alignItems: 'center', flexShrink: 0, lineHeight: 0 }}
      onClick={
        inOption
          ? (e) => {
              e.stopPropagation();
              if (!locked) toggle();
            }
          : undefined
      }
    >
      <Checkbox
        inert={inOption || undefined}
        size="1"
        variant="classic"
        checked={state === 'indeterminate' ? 'indeterminate' : state !== 'unchecked'}
        disabled={locked}
        aria-label={description ? `${name}, ${description}` : name}
        onCheckedChange={toggle}
        onClick={(e) => e.stopPropagation()}
      />
    </span>
  );
  if (pickLockReason) return <Tooltip content={pickLockReason}>{checkbox}</Tooltip>;
  if (state !== 'inherited' || !includedByName) return checkbox;
  return <Tooltip content={t('chat.treeIncludedWith', { name: includedByName })}>{checkbox}</Tooltip>;
}

// ── Expand arrow ──

export function ExpandArrow({
  name,
  hasChildren,
  expanded,
  onToggle,
}: {
  name: string;
  hasChildren: boolean;
  expanded: boolean;
  onToggle: () => void;
}) {
  const { t } = useTranslation();
  if (!hasChildren) return <span style={{ width: CHEVRON_BOX_PX, flexShrink: 0 }} aria-hidden />;
  return (
    <button
      type="button"
      aria-expanded={expanded}
      aria-label={t(expanded ? 'chat.treeCollapse' : 'chat.treeExpand', { name })}
      onClick={(e) => {
        e.stopPropagation();
        onToggle();
      }}
      style={{
        width: CHEVRON_BOX_PX,
        height: CHEVRON_BOX_PX,
        flexShrink: 0,
        display: 'inline-flex',
        alignItems: 'center',
        justifyContent: 'center',
        background: 'none',
        border: 'none',
        padding: 0,
        cursor: 'pointer',
        color: 'var(--slate-11)',
      }}
    >
      <MaterialIcon name={expanded ? 'expand_more' : 'chevron_right'} size={18} />
    </button>
  );
}

export function LoadMoreLink({ loading, onClick }: { loading: boolean; onClick: () => void }) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={loading}
      style={{
        background: 'none',
        border: 'none',
        cursor: loading ? 'default' : 'pointer',
        color: 'var(--olive-11)',
        fontSize: 12,
        padding: 0,
        textAlign: 'left',
      }}
    >
      {loading ? t('agentBuilder.loadingMore') : t('agentBuilder.loadMore')}
    </button>
  );
}

// ── Children of one node, loaded page by page ──

interface ChildrenState {
  items: KnowledgeHubNode[];
  nextCursor: string | null;
  status: 'loading' | 'ready' | 'error';
  loadingMore: boolean;
  /** The node `items` belong to. */
  loadedFor: string;
}

const NO_CHILDREN: ChildrenState = { items: [], nextCursor: null, status: 'loading', loadingMore: false, loadedFor: '' };

/**
 * An empty `nodeId` loads nothing. When `nodeId` changes, as when the @ menu
 * opens another level, what was loaded for the old node is dropped, and a
 * response that arrives for it late is ignored: its cursor is not valid for
 * any other node.
 */
export function useNodeChildren(nodeType: string, nodeId: string) {
  const viewer = useKnowledgeHubViewer();
  const [state, setState] = useState<ChildrenState>(NO_CHILDREN);
  // Bumped on every node or viewer change: a page asked before it is dropped,
  // even for the same node and viewer again (A, then B, then A).
  const generationRef = useRef(0);

  const load = useCallback(
    async (cursor: string | null) => {
      const generation = generationRef.current;
      setState((s) => (cursor ? { ...s, loadingMore: true } : { ...NO_CHILDREN, items: s.loadedFor === nodeId ? s.items : [] }));
      try {
        const res = await KnowledgeHubApi.getNodeChildren(nodeType as NodeType, nodeId, {
          onlyContainers: false,
          limit: CHILDREN_PAGE_SIZE,
          sortBy: 'name',
          sortOrder: 'asc',
          ...(cursor ? { cursor } : {}),
          // The row shows the failure; a node the user cannot open is not a toast.
          quiet: true,
          ...(viewer ? { viewer } : {}),
        });
        if (generationRef.current !== generation) return;
        setState((s) => {
          const kept = cursor && s.loadedFor === nodeId ? s.items : [];
          const seen = new Set(kept.map((item) => item.id));
          return {
            items: [...kept, ...res.items.filter((item) => !seen.has(item.id))],
            nextCursor: res.pagination?.nextCursor ?? null,
            status: 'ready',
            loadingMore: false,
            loadedFor: nodeId,
          };
        });
      } catch {
        if (generationRef.current !== generation) return;
        setState((s) => (cursor ? { ...s, loadingMore: false } : { ...s, status: 'error' }));
      }
    },
    [nodeType, nodeId, viewer]
  );

  useEffect(() => {
    generationRef.current += 1;
    if (nodeId) void load(null);
    else setState(NO_CHILDREN);
  }, [load, nodeId]);

  const current = state.loadedFor === nodeId;
  return {
    ...state,
    // Nothing loaded for this node yet means no page after it either.
    nextCursor: current ? state.nextCursor : null,
    retry: () => void load(null),
    loadMore: () => {
      if (current && state.nextCursor && !state.loadingMore) void load(state.nextCursor);
    },
  };
}

/** The loading rows of a picker list: the shared list skeleton, at the list's indent. */
export function TreeLoadShimmer({
  indent,
  exiting,
  appearDelayMs,
}: {
  indent?: string;
  exiting?: boolean;
  /** 0 when the caller already waits with useDeferredLoading. */
  appearDelayMs?: number;
}) {
  const { t } = useTranslation();
  return (
    <ListSkeleton
      variant="menu-row"
      exiting={exiting}
      appearDelayMs={appearDelayMs}
      statusLabel={t('chat.loadingSources', { defaultValue: 'Loading sources…' })}
      style={indent ? { paddingLeft: indent, boxSizing: 'border-box' } : undefined}
    />
  );
}

/** The rows under an expanded node. Mounted on first expand, kept while collapsed. */
export function KnowledgeTreeChildren({
  parent,
  depth,
  filters,
  onSelectionChange,
  readOnly,
}: TreeSelectionProps & { parent: KnowledgeTreeNode; depth: number }) {
  const { t } = useTranslation();
  const { items, status, nextCursor, loadingMore, retry, loadMore } = useNodeChildren(parent.nodeType, parent.id);
  const loading = useDeferredLoading(status === 'loading');
  const indent = `calc(var(--space-3) + ${depth * INDENT_PER_LEVEL_PX}px)`;
  const note: React.CSSProperties = { paddingLeft: indent, height: 'var(--space-6)' };

  if (loading.visible) {
    return <TreeLoadShimmer indent={indent} exiting={loading.exiting} appearDelayMs={0} />;
  }
  // A fast load shows nothing until its rows arrive.
  if (status === 'loading') return null;
  if (status === 'error') {
    return (
      <Flex align="center" gap="2" style={note}>
        <Text size="1" style={{ color: 'var(--red-11)' }}>
          {t('chat.treeLoadFailed')}
        </Text>
        <button
          type="button"
          onClick={retry}
          style={{ background: 'none', border: 'none', padding: 0, cursor: 'pointer', color: 'var(--olive-11)', fontSize: 12 }}
        >
          {t('chat.treeRetry')}
        </button>
      </Flex>
    );
  }
  if (items.length === 0) {
    return (
      <Flex align="center" style={note}>
        <Text size="1" style={{ color: 'var(--slate-11)' }}>
          {t('chat.treeEmpty')}
        </Text>
      </Flex>
    );
  }

  const ancestorIds = [...parent.ancestorIds, parent.id];
  return (
    <Flex direction="column" gap="1" style={{ width: '100%', minWidth: 0 }}>
      {/* Rows that replace a skeleton arrive at once, without a staggered entrance. */}
      {items.map((item) => (
        <Box key={item.id}>
        <KnowledgeTreeRow
          node={{
            id: item.id,
            name: item.name,
            nodeType: item.nodeType,
            connector: item.connector ?? parent.connector,
            hasChildren: item.hasChildren,
            ancestorIds,
            mimeType: item.mimeType,
            extension: item.extension,
          }}
          depth={depth}
          filters={filters}
          onSelectionChange={onSelectionChange}
          readOnly={readOnly}
        />
        </Box>
      ))}
      {nextCursor ? (
        <Flex align="center" style={note}>
          <LoadMoreLink loading={loadingMore} onClick={loadMore} />
        </Flex>
      ) : null}
    </Flex>
  );
}

export function KnowledgeTreeRow({
  node,
  depth,
  filters,
  onSelectionChange,
  readOnly,
}: TreeSelectionProps & { node: KnowledgeTreeNode; depth: number }) {
  const [expanded, setExpanded] = useState(false);
  const [everExpanded, setEverExpanded] = useState(false);
  const [hovered, setHovered] = useState(false);
  const selection = useNodeSelection(node, { filters, onSelectionChange, readOnly });

  return (
    <Flex direction="column" gap="1" style={{ width: '100%', minWidth: 0 }}>
      <Flex
        align="center"
        gap="2"
        onMouseEnter={() => setHovered(true)}
        onMouseLeave={() => setHovered(false)}
        onClick={selection.toggle}
        role="presentation"
        style={{
          width: '100%',
          minWidth: 'min-content',
          boxSizing: 'border-box',
          height: 'var(--space-6)',
          paddingLeft: `calc(var(--space-3) + ${depth * INDENT_PER_LEVEL_PX}px)`,
          paddingRight: 'var(--space-2)',
          borderRadius: 'var(--radius-1)',
          backgroundColor: hovered ? 'var(--fill-muted)' : 'transparent',
          cursor: selection.locked ? 'default' : 'pointer',
        }}
      >
        <ExpandArrow
          name={node.name}
          hasChildren={Boolean(node.hasChildren)}
          expanded={expanded}
          onToggle={() => {
            setExpanded((open) => !open);
            setEverExpanded(true);
          }}
        />
        <NodeCheckbox name={node.name} description={node.subtitle} selection={selection} />
        <span style={{ display: 'inline-flex', flexShrink: 0, alignItems: 'center', lineHeight: 0 }} aria-hidden>
          <KbNodeNameIcon
            isKnowledgeHub
            nodeType={node.nodeType as NodeType}
            connector={node.connector ?? null}
            mimeType={node.mimeType}
            extension={node.extension}
            name={node.name}
            size={16}
          />
        </span>
        <Text
          size="2"
          truncate
          title={node.name}
          style={{
            color: 'var(--text-secondary)',
            flexShrink: node.subtitle ? 0 : 1,
            maxWidth: node.subtitle ? '60%' : undefined,
            minWidth: node.subtitle ? undefined : NAME_MIN_PX,
          }}
        >
          {node.name}
        </Text>
        {node.subtitle ? (
          <Text size="1" truncate title={node.subtitle} style={{ color: 'var(--slate-11)', minWidth: 0 }}>
            {node.subtitle}
          </Text>
        ) : null}
      </Flex>
      {everExpanded ? (
        <Box style={{ display: expanded ? 'block' : 'none', width: '100%', minWidth: 0 }}>
          <KnowledgeTreeChildren
            parent={node}
            depth={depth + 1}
            filters={filters}
            onSelectionChange={onSelectionChange}
            readOnly={readOnly}
          />
        </Box>
      ) : null}
    </Flex>
  );
}

/** Lookups running at once, whichever hooks asked. */
const MAX_PLACE_LOOKUPS = 20;
const MAX_PLACE_ATTEMPTS = 3;
const PLACE_RETRY_MS = 3000;
// What one hook learns outlives it: the @ menu mounts a new hook each time it opens, and a lookup asked by the last one
// may still be failing or waiting to be asked again. Keyed per viewer (`askedAs`).
/** Asked: in flight, or waiting for its next attempt. */
const placeAsked = new Set<string>();
/** Asked and not answered yet. */
const placeInFlight = new Set<string>();
/** Attempts that failed with a server or network error, until one succeeds or Retry starts again. */
const placeAttempts = new Map<string, number>();
/** The next attempt of a lookup that failed, while it waits. */
const placeRetryTimers = new Map<string, ReturnType<typeof setTimeout>>();
/** Every mounted hook: a retry timer or a failure may belong to a hook that is gone, so all of them hear of it. */
const placeListeners = new Set<() => void>();
const placesChanged = () => placeListeners.forEach((listener) => listener());
/** Bumped when the session ends or another person signs in: an answer to a lookup asked before then changes nothing. */
let placeEpoch = 0;
/**
 * Forgets every lookup: they were the last person's. A hook still showing sources asks again at once for the next
 * person, so nothing waits on a request of the last session, which never settles.
 */
function forgetPlaces(): void {
  placeEpoch += 1;
  placeRetryTimers.forEach((timer) => clearTimeout(timer));
  placeRetryTimers.clear();
  placeAsked.clear();
  placeInFlight.clear();
  placeAttempts.clear();
  // Signed out, nobody is shown sources: the hooks ask when the next person signs in.
  if (getCurrentUserId() !== null) placesChanged();
}
// The places are forgotten with the chat store at session end, so the next person must ask again.
onSessionEnd(forgetPlaces);
let placesUserId: string | null | undefined;
/**
 * Another person signed in without a session end. Installed by the first hook, not as this module loads: modules that
 * load with the app's config import this one.
 */
function watchPlacesUser(): void {
  if (placesUserId !== undefined) return;
  placesUserId = getCurrentUserId();
  useAuthStore.subscribe(() => {
    const userId = getCurrentUserId();
    if (userId === placesUserId) return;
    placesUserId = userId;
    forgetPlaces();
  });
}

/**
 * Learns where nodes sit in the tree when it was not walked down to them: a
 * selection restored from a message, handed over from All Records, saved on an
 * agent or a project, or a search result. Until it is known, the nodes above
 * show unticked, and ticking one does not replace what is under it.
 *
 * `nodes` give each id the type its lookup needs; a record group looked up as a
 * record is a 400.
 *
 * Returns the ids whose lookup has failed (a server or network error, not a
 * refusal) and that are not placed yet, those among them that failed on every
 * attempt, and `retry`, which asks for them again. A node this hook meets while
 * its lookup waits for its next attempt is asked at once, within the same
 * attempts.
 */
export function useNodePlaces(nodes: Array<{ id: string; nodeType: string }>): NodePlacesState {
  // Asked per viewer: someone else may reach what you cannot.
  const viewer = useKnowledgeHubViewer();
  const askedAs = useCallback((id: string) => `${viewer?.id ?? ''}\u0000${id}`, [viewer]);
  const metaCache = useChatStore((s) => s.collectionMetaCache);
  const setCollectionMetaCache = useChatStore((s) => s.setCollectionMetaCache);
  const [retryTick, setRetryTick] = useState(0);
  // The nodes this hook has met: the first time, one waiting for its next attempt is asked now.
  const met = useRef(new Set<string>());
  // What `met` holds belongs to this epoch; after a session end or a change of person it starts over.
  const epoch = useRef(placeEpoch);
  useEffect(() => {
    watchPlacesUser();
    const listener = () => setRetryTick((n) => n + 1);
    placeListeners.add(listener);
    return () => {
      placeListeners.delete(listener);
    };
  }, []);
  // Every node not placed yet. What was already asked is left out in the effect, not here: `placeAsked` changes
  // outside React, and a key read from it during a render React throws away would never change again.
  const unplaced = nodes
    // A stand-in for a source you can't open names nothing to look up.
    .filter(({ id, nodeType }) => !isHiddenSource(id) && nodeType !== HIDDEN_NODE_TYPE && metaCache[id]?.nodeType !== HIDDEN_NODE_TYPE)
    // Your own refusal (unavailable, no place) does not answer for another viewer.
    .filter(({ id }) => !metaCache[id]?.ancestorIds || (viewer && metaCache[id]?.unavailable))
    .map(({ id, nodeType }) => `${id}:${nodeType}`)
    .join(',');

  useEffect(() => {
    if (epoch.current !== placeEpoch) {
      epoch.current = placeEpoch;
      met.current.clear();
    }
    const askedIn = placeEpoch;
    const entries = unplaced ? unplaced.split(',') : [];
    for (const entry of entries) {
      const key = askedAs(entry.split(':')[0]);
      if (met.current.has(key)) continue;
      met.current.add(key);
      // Met again (the menu opened anew) while it waits: ask now, still within its attempts.
      const timer = placeRetryTimers.get(key);
      if (timer !== undefined) {
        clearTimeout(timer);
        placeRetryTimers.delete(key);
        placeAsked.delete(key);
      }
    }
    const batch = entries
      .filter((entry) => {
        const id = entry.split(':')[0];
        // Placed since this list was drawn: asked no more.
        if (!viewer && useChatStore.getState().collectionMetaCache[id]?.ancestorIds) return false;
        return id && !placeAsked.has(askedAs(id));
      })
      .slice(0, Math.max(0, MAX_PLACE_LOOKUPS - placeInFlight.size));
    for (const entry of batch) {
      const [id, typeHint] = entry.split(':');
      placeAsked.add(askedAs(id));
      placeInFlight.add(askedAs(id));
      const cachedType = useChatStore.getState().collectionMetaCache[id]?.nodeType;
      void KnowledgeHubApi.getNodeChildren((typeHint || cachedType || 'record') as NodeType, id, {
        onlyContainers: false,
        limit: 1,
        include: 'breadcrumbs',
        // A node deleted or no longer readable is not an error the user can act on here.
        quiet: true,
        ...(viewer ? { viewer } : {}),
      })
        .then((res) => {
          // Asked for the last person, or in the last session.
          if (askedIn !== placeEpoch) return;
          const path = res.breadcrumbs ?? [];
          const self = path[path.length - 1];
          if (self?.id !== id) return;
          placeAttempts.delete(askedAs(id));
          const cache = useChatStore.getState().collectionMetaCache;
          const update: Record<string, CollectionMeta> = {};
          // The nodes above learn their own place from the same path.
          path.slice(0, -1).forEach((crumb, i) => {
            const existing = cache[crumb.id];
            if (existing?.ancestorIds) return;
            update[crumb.id] = {
              name: existing?.name || crumb.name,
              nodeType: existing?.nodeType || crumb.nodeType,
              connector: existing?.connector ?? '',
              ancestorIds: path.slice(0, i).map((c) => c.id),
            };
          });
          // Read now, not before the request: the node may have been ticked meanwhile.
          const known = cache[id];
          update[id] = {
            name: known?.name || self.name,
            nodeType: known?.nodeType || self.nodeType,
            connector: known?.connector ?? '',
            ancestorIds: path.slice(0, -1).map((crumb) => crumb.id),
            // The mark is your own chat's; the account opening the node does not lift it.
            ...(viewer && known?.unavailable ? { unavailable: true } : {}),
          };
          setCollectionMetaCache(update);
          // Placed. Should a later refusal take the place away, it is asked for anew once the source opens again.
          if (!viewer) placeAsked.delete(askedAs(id));
        })
        .catch((err: { statusCode?: number }) => {
          if (askedIn !== placeEpoch) return;
          // Not found or not readable: a pill that says so, never its raw id.
          const status = err?.statusCode ?? 0;
          // A place is the same for everyone, but whether a node can be opened
          // is not: what another viewer cannot open is left unmarked, since
          // the mark is shared with your own chat.
          // Any other failure says nothing about access: asked again, as after a server error.
          const refused = status === 403 || status === 404;
          if (refused && viewer) return;
          if (refused) {
            placeAttempts.delete(askedAs(id));
            const known = useChatStore.getState().collectionMetaCache[id];
            setCollectionMetaCache({
              [id]: {
                // A name seen while it could be opened is not kept: a source you can't open shows no name.
                name: '',
                nodeType: known?.nodeType || typeHint || 'record',
                connector: known?.connector ?? '',
                ancestorIds: known?.ancestorIds ?? [],
                unavailable: true,
                refusedAt: Date.now(),
              },
            });
            // Settled; once a later check finds it open, its place is asked for anew.
            placeAsked.delete(askedAs(id));
            return;
          }
          const key = askedAs(id);
          const attempts = (placeAttempts.get(key) ?? 0) + 1;
          placeAttempts.set(key, attempts);
          if (attempts < MAX_PLACE_ATTEMPTS) {
            placeRetryTimers.set(
              key,
              setTimeout(() => {
                placeRetryTimers.delete(key);
                placeAsked.delete(key);
                placesChanged();
              }, PLACE_RETRY_MS * attempts)
            );
          }
          // Every hook showing it learns it failed, the one that asked may be gone.
          placesChanged();
        })
        .finally(() => {
          if (askedIn !== placeEpoch) return;
          placeInFlight.delete(askedAs(id));
          // Room for the next ones, which another hook may be waiting to ask.
          placesChanged();
        });
    }
  }, [unplaced, retryTick, viewer, askedAs, setCollectionMetaCache]);

  const attemptsOf = (id: string) => (metaCache[id]?.ancestorIds ? 0 : (placeAttempts.get(askedAs(id)) ?? 0));
  const failingKey = nodes
    .filter(({ id }) => attemptsOf(id) > 0)
    .map(({ id }) => id)
    .join(',');
  const failedKey = nodes
    .filter(({ id }) => attemptsOf(id) >= MAX_PLACE_ATTEMPTS)
    .map(({ id }) => id)
    .join(',');
  const retry = useCallback(() => {
    for (const id of failingKey ? failingKey.split(',') : []) {
      const key = askedAs(id);
      // One still being asked keeps its request; the others start again.
      if (placeInFlight.has(key)) continue;
      const timer = placeRetryTimers.get(key);
      if (timer !== undefined) clearTimeout(timer);
      placeRetryTimers.delete(key);
      placeAsked.delete(key);
      placeAttempts.delete(key);
    }
    placesChanged();
  }, [failingKey, askedAs]);
  const failing = useMemo(() => (failingKey ? failingKey.split(',') : []), [failingKey]);
  const failed = useMemo(() => (failedKey ? failedKey.split(',') : []), [failedKey]);
  return { failing, failed, retry };
}

export interface NodePlacesState {
  /**
   * Ids not placed whose lookup failed at least once: shown as not loaded until one attempt succeeds, also while the
   * next attempt waits or runs, and in every hook that meets them later.
   */
  failing: readonly string[];
  /** Those of `failing` that failed on every attempt: no attempt follows unless `retry` is called. */
  failed: readonly string[];
  retry(): void;
}

export function useSelectionPlaces(filters: ChatKnowledgeFilters): void {
  const groupIds = new Set(filters.recordGroups ?? []);
  useNodePlaces(
    BELOW_APP_KEYS.flatMap((key) => filters[key] ?? []).map((id) => ({
      id,
      nodeType: groupIds.has(id) ? 'recordGroup' : 'record',
    }))
  );
}

const ROOT_ROW: React.CSSProperties = {
  width: '100%',
  minWidth: 0,
  boxSizing: 'border-box',
  height: 'var(--space-7)',
  backgroundColor: 'var(--surface-subtle)',
  border: '1px solid var(--border-subtle)',
  borderRadius: 'var(--radius-1)',
  paddingLeft: 'var(--space-3)',
  paddingRight: 'var(--space-2)',
  transition: 'background-color var(--motion-micro) var(--motion-ease)',
  cursor: 'pointer',
};

/**
 * How a root row is drawn. `apps-panel` is the chat's apps panel: the medium
 * radius, even side padding and a 16px mark. Other pickers keep the default.
 */
export type KnowledgeTreeRootAppearance = 'default' | 'apps-panel';

const APPS_PANEL_ROOT_ROW: React.CSSProperties = {
  ...ROOT_ROW,
  borderRadius: 'var(--radius-2)',
  paddingLeft: 'var(--space-2)',
};

/**
 * A top-level row of a picker (an app, a collection, or a node a scope is
 * limited to) with its checkbox, and under it, once expanded, what it holds.
 */
export function KnowledgeTreeRoot({
  node,
  filters,
  onSelectionChange,
  readOnly,
  appearance = 'default',
}: TreeSelectionProps & { node: KnowledgeTreeNode; appearance?: KnowledgeTreeRootAppearance }) {
  const [expanded, setExpanded] = useState(false);
  const [everExpanded, setEverExpanded] = useState(false);
  useSelectionPlaces(filters);
  const selection = useNodeSelection(node, { filters, onSelectionChange, readOnly });
  const isCollection = node.nodeType === 'app' && (node.connector ?? '').trim().toUpperCase() === 'KB';
  const appsPanel = appearance === 'apps-panel';
  const markSize = appsPanel ? 16 : 20;
  const shownName = node.label ?? node.name;

  return (
    <Flex direction="column" gap="1" style={{ width: '100%', minWidth: 0 }}>
      <Flex
        align="center"
        gap="2"
        style={{ ...(appsPanel ? APPS_PANEL_ROOT_ROW : ROOT_ROW), cursor: selection.locked ? 'default' : 'pointer' }}
        onClick={selection.toggle}
        role="presentation"
      >
        <ExpandArrow
          name={shownName}
          hasChildren={Boolean(node.hasChildren)}
          expanded={expanded}
          onToggle={() => {
            setExpanded((open) => !open);
            setEverExpanded(true);
          }}
        />
        <NodeCheckbox name={shownName} selection={selection} />
        <span style={{ display: 'inline-flex', flexShrink: 0, alignItems: 'center', lineHeight: 0 }} aria-hidden>
          {isCollection ? (
            <CollectionLeadingIcon sourceType="KB" size={markSize} />
          ) : (
            <KbNodeNameIcon
              isKnowledgeHub
              nodeType={node.nodeType as NodeType}
              connector={node.connector || null}
              mimeType={node.mimeType}
              extension={node.extension}
              name={node.name}
              size={markSize}
            />
          )}
        </span>
        <Text size="2" weight="medium" truncate style={{ color: 'var(--text-secondary)' }}>
          {shownName}
        </Text>
      </Flex>
      {everExpanded ? (
        <Box style={{ display: expanded ? 'block' : 'none', width: '100%', minWidth: 0 }}>
          <KnowledgeTreeChildren
            parent={node}
            depth={1}
            filters={filters}
            onSelectionChange={onSelectionChange}
            readOnly={readOnly}
          />
        </Box>
      ) : null}
    </Flex>
  );
}

/**
 * A source that is searched only in some of its nodes: a row like a connector's,
 * and under it those nodes, as if it were opened on just them. It has no checkbox
 * of its own; ticking it would widen the search to the whole source.
 */
export function KnowledgeTreeGroup({
  title,
  icon,
  meta,
  nodes,
  filters,
  onSelectionChange,
  readOnly,
}: TreeSelectionProps & { title: string; icon: React.ReactNode; meta?: string; nodes: KnowledgeTreeNode[] }) {
  const [expanded, setExpanded] = useState(true);
  useSelectionPlaces(filters);
  const toggle = () => setExpanded((open) => !open);

  return (
    <Flex direction="column" gap="1" style={{ width: '100%', minWidth: 0 }}>
      <Flex align="center" gap="2" style={ROOT_ROW} onClick={toggle} role="presentation">
        <ExpandArrow name={title} hasChildren expanded={expanded} onToggle={toggle} />
        <span style={{ display: 'inline-flex', flexShrink: 0, alignItems: 'center', lineHeight: 0 }} aria-hidden>
          {icon}
        </span>
        <Text size="2" weight="medium" truncate style={{ color: 'var(--text-secondary)', minWidth: 0 }}>
          {title}
        </Text>
        {meta ? (
          <Text size="1" style={{ color: 'var(--slate-11)', flexShrink: 0 }}>
            {meta}
          </Text>
        ) : null}
      </Flex>
      {/* Hidden, not unmounted, so what was opened below stays open. */}
      <Flex direction="column" gap="1" style={{ display: expanded ? 'flex' : 'none', width: '100%', minWidth: 0 }}>
        {nodes.map((node) => (
          <KnowledgeTreeRow
            key={node.id}
            node={node}
            depth={1}
            filters={filters}
            onSelectionChange={onSelectionChange}
            readOnly={readOnly}
          />
        ))}
      </Flex>
    </Flex>
  );
}

// ── Search below the roots ──

const SEARCH_PAGE_SIZE = 20;

/**
 * Where a search looks: everything the user reaches (optionally only
 * connectors or only collections), or only under the given roots, as in an
 * agent's or a project's sources.
 */
export interface KnowledgeSearchScope {
  origins?: 'CONNECTOR' | 'COLLECTION';
  roots?: Array<{ id: string; nodeType: string }>;
}

type SearchParent = { id: string; nodeType: string };

/** A next page still to load, under one root, or everywhere when there is no parent. */
interface SearchPage {
  parent?: SearchParent;
  /** The names of the apps and collections themselves, not what is in them. */
  roots?: boolean;
  cursor: string;
}

interface SearchState {
  items: KnowledgeHubNode[];
  more: SearchPage[];
  status: 'idle' | 'loading' | 'ready' | 'error' | 'short';
  loadingMore: boolean;
}

const IDLE_SEARCH: SearchState = { items: [], more: [], status: 'idle', loadingMore: false };
const SEARCH_CONCURRENCY = 4;

/** Runs `task` over `inputs`, at most SEARCH_CONCURRENCY at a time, keeping the order. */
async function inBatches<T, R>(inputs: T[], task: (input: T) => Promise<R>): Promise<R[]> {
  const out: R[] = [];
  for (let i = 0; i < inputs.length; i += SEARCH_CONCURRENCY) {
    out.push(...(await Promise.all(inputs.slice(i, i + SEARCH_CONCURRENCY).map(task))));
  }
  return out;
}

function mergeUnique(kept: KnowledgeHubNode[], more: KnowledgeHubNode[]): KnowledgeHubNode[] {
  const seen = new Set(kept.map((item) => item.id));
  const added: KnowledgeHubNode[] = [];
  for (const item of more) {
    if (seen.has(item.id)) continue;
    seen.add(item.id);
    added.push(item);
  }
  return [...kept, ...added];
}

function useKnowledgeSearch(query: string, scope: KnowledgeSearchScope) {
  const viewer = useKnowledgeHubViewer();
  const [state, setState] = useState<SearchState>(IDLE_SEARCH);
  // Roots given but none listed means nowhere to look, never everywhere.
  const rootsKey =
    scope.roots === undefined ? null : scope.roots.map((root) => `${root.nodeType}:${root.id}`).join(',');
  const origins = scope.origins;
  // One controller for the first page and every page after it: a new query or
  // scope drops whatever is still on its way.
  const controllerRef = useRef<AbortController | null>(null);

  const fetchPages = useCallback(
    async (pages: Array<Partial<SearchPage>>, signal: AbortSignal) => {
      const results = await inBatches(pages, ({ parent, roots, cursor }) =>
        KnowledgeHubApi.searchNodes({
          q: query,
          parent,
          origins,
          limit: SEARCH_PAGE_SIZE,
          cursor,
          signal,
          ...(roots ? { flattened: false, nodeTypes: 'app' } : {}),
          ...(viewer ? { viewer } : {}),
        }).then((page) => ({ parent, roots, items: page.items, cursor: page.pagination?.nextCursor ?? null }))
      );
      return {
        items: results.reduce<KnowledgeHubNode[]>((all, page) => mergeUnique(all, page.items), []),
        more: results.flatMap(({ parent, roots, cursor }) => (cursor ? [{ parent, roots, cursor }] : [])),
      };
    },
    [query, origins, viewer]
  );

  useEffect(() => {
    controllerRef.current?.abort();
    const trimmed = query.trim();
    if (trimmed.length < KB_MIN_SEARCH_QUERY_LENGTH) {
      setState(trimmed ? { ...IDLE_SEARCH, status: 'short' } : IDLE_SEARCH);
      return;
    }
    if (rootsKey === '') {
      setState({ ...IDLE_SEARCH, status: 'ready' });
      return;
    }
    const controller = new AbortController();
    controllerRef.current = controller;
    setState({ ...IDLE_SEARCH, status: 'loading' });
    // Searching everywhere never returns an app or a collection itself, and the picker lists only the pages it has
    // loaded, so their names are asked for too, first.
    const firstPages: Array<Partial<SearchPage>> =
      rootsKey === null
        ? [{ roots: true }, {}]
        : rootsKey.split(',').map((entry) => {
            const at = entry.indexOf(':');
            return { parent: { nodeType: entry.slice(0, at), id: entry.slice(at + 1) } };
          });
    fetchPages(firstPages, controller.signal)
      .then(({ items, more }) => {
        if (!controller.signal.aborted) setState({ items, more, status: 'ready', loadingMore: false });
      })
      .catch(() => {
        if (!controller.signal.aborted) setState({ ...IDLE_SEARCH, status: 'error' });
      });
    return () => controller.abort();
  }, [query, rootsKey, fetchPages]);

  const loadMore = useCallback(() => {
    const controller = controllerRef.current;
    if (!controller || state.more.length === 0 || state.loadingMore) return;
    const pages = state.more;
    setState((s) => ({ ...s, loadingMore: true }));
    fetchPages(pages, controller.signal)
      .then(({ items, more }) => {
        if (controller.signal.aborted) return;
        setState((s) => ({ ...s, items: mergeUnique(s.items, items), more, loadingMore: false }));
      })
      .catch(() => {
        if (!controller.signal.aborted) setState((s) => ({ ...s, loadingMore: false }));
      });
  }, [state.more, state.loadingMore, fetchPages]);

  return { ...state, hasMore: state.more.length > 0, loadMore };
}

/**
 * Folders, record groups and records whose name contains `query`, at any
 * depth, and (searching everywhere) the apps and collections of that name,
 * each with where it sits and the same checkbox as in the tree.
 * `excludeIds` are rows the picker already lists (matching roots).
 */
export function KnowledgeSearchResults({
  query,
  scope,
  excludeIds,
  emptyText,
  filters,
  onSelectionChange,
  readOnly,
}: TreeSelectionProps & {
  query: string;
  scope: KnowledgeSearchScope;
  excludeIds: Set<string>;
  /** Shown when neither the listed roots nor the search match; null when roots matched. */
  emptyText: string | null;
}) {
  const { t } = useTranslation();
  const { items, status, hasMore, loadingMore, loadMore } = useKnowledgeSearch(query, scope);
  const metaCache = useChatStore((s) => s.collectionMetaCache);
  const shown = items.filter((item) => !excludeIds.has(item.id));
  useNodePlaces(shown.filter((item) => item.nodeType !== 'app').map((item) => ({ id: item.id, nodeType: item.nodeType })));
  const loading = useDeferredLoading(status === 'loading');

  const note: React.CSSProperties = { paddingLeft: 'var(--space-1)', minHeight: 'var(--space-6)' };
  if (status === 'idle') return null;
  if (status === 'short') {
    return (
      <Flex align="center" style={note} role="status">
        <Text size="1" style={{ color: 'var(--neutral-a11)' }}>
          {t('chat.nodeSearchTooShort', { defaultValue: 'Type at least 2 characters' })}
        </Text>
      </Flex>
    );
  }
  if (loading.visible && (status === 'loading' || status === 'ready')) {
    return <TreeLoadShimmer exiting={loading.exiting} appearDelayMs={0} />;
  }
  // A fast search shows nothing until its rows arrive.
  if (status === 'loading') return null;
  if (status === 'error') {
    return (
      <Flex align="center" style={note} role="alert">
        <Text size="1" style={{ color: 'var(--red-11)' }}>
          {t('chat.treeSearchFailed')}
        </Text>
      </Flex>
    );
  }
  if (shown.length === 0) {
    return emptyText ? (
      <Flex align="center" justify="center" style={{ padding: 'var(--space-4)' }}>
        <Text size="2" style={{ color: 'var(--slate-11)' }}>
          {emptyText}
        </Text>
      </Flex>
    ) : null;
  }

  return (
    <Flex direction="column" gap="1" style={{ width: '100%', minWidth: 0 }}>
      <Flex align="center" style={{ height: 28, paddingLeft: 'var(--space-1)' }}>
        <Text size="1" style={{ color: 'var(--olive-11)' }}>
          {t('chat.treeSearchMatches')}
        </Text>
      </Flex>
      {shown.map((item) => {
        const ancestorIds = item.nodeType === 'app' ? [] : metaCache[item.id]?.ancestorIds;
        const path = (ancestorIds ?? []).map((id) => metaCache[id]?.name).filter(Boolean);
        return (
          <Box key={item.id}>
          <KnowledgeTreeRow
            node={{
              id: item.id,
              name: item.name,
              nodeType: item.nodeType,
              connector: item.connector || (item.origin === 'COLLECTION' ? 'KB' : ''),
              // Opened only once its place is known, so what is under it is placed too.
              hasChildren: Boolean(item.hasChildren && ancestorIds),
              ancestorIds: ancestorIds ?? [],
              placeUnknown: !ancestorIds,
              mimeType: item.mimeType,
              extension: item.extension,
              subtitle: path.length > 0 ? path.join(' / ') : item.parent?.name,
            }}
            depth={0}
            filters={filters}
            onSelectionChange={onSelectionChange}
            readOnly={readOnly}
          />
          </Box>
        );
      })}
      {hasMore ? (
        <Flex align="center" style={note}>
          <LoadMoreLink loading={loadingMore} onClick={loadMore} />
        </Flex>
      ) : null}
    </Flex>
  );
}
