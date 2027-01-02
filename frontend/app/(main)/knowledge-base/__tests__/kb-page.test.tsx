import React, { useSyncExternalStore } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { useToastStore } from '@/lib/store/toast-store';
import { useUploadStore } from '@/lib/store/upload-store';
import { useAuthStore } from '@/config';
import { usePendingChatStore } from '@/lib/store/pending-chat-store';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { clearSessionCache } from '@/lib/api/session-cache';
import { refusedPictures } from '@/lib/api/upload-readiness';
import { useKnowledgeBaseStore } from '../store';
import { resetKnowledgeBaseSession } from '../utils/sidebar-session';
import axe from 'axe-core';
import KnowledgeBasePage from '../page';
import KnowledgeBaseSidebarSlot from '../../@sidebar/knowledge-base/page';
import { loadMoreNodeChildrenPage, loadMoreRootAppList } from '../utils/sidebar-paginated-fetch';
import { mergeChildrenIntoTree } from '../utils/tree-builder';
import { nodeError, serverRefusal } from '@/lib/api/__tests__/server-refusal';
import type { EnhancedFolderTreeNode, KnowledgeHubNode, NodePermissions } from '../types';
import {
  collection,
  createNavigation,
  folderResponse,
  hubChildrenFake,
  hubNode,
  hubResponse,
  OWNER_PERMISSIONS,
  openRowMenu,
  pageCursor,
  pagedByCursor,
  queryRow,
  installBrowserShims,
  renderInTheme,
  row,
} from './kb-page-harness';

// Every test here mounts the whole page (some with the sidebar and dozens of
// rows); on a busy machine under coverage they run past Vitest's 5 s default.
vi.setConfig({ testTimeout: 20_000 });

const nav = vi.hoisted(() => ({ current: null as ReturnType<typeof createNavigation> | null }));
// What the page asks the edition about its extra listing parameters. The default is this edition's: none, known.
const extraEdition = vi.hoisted(() => {
  const NONE = { keys: [] as readonly string[], known: true } as { keys: readonly string[]; known: boolean; unreadable?: boolean };
  let state = NONE;
  const listeners = new Set<() => void>();
  return {
    NONE,
    interpret: null as null | ((input: { error?: unknown; data?: unknown; bag?: Record<string, string> }) => unknown),
    normalize: null as null | ((bag: Record<string, string> | undefined) => Record<string, string> | undefined),
    get: () => state,
    set(next: { keys: readonly string[]; known: boolean; unreadable?: boolean }) {
      state = next;
      listeners.forEach((l) => l());
    },
    subscribe(l: () => void) {
      listeners.add(l);
      return () => listeners.delete(l);
    },
  };
});
const router = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn(), prefetch: vi.fn() }));

vi.mock('next/navigation', () => ({
  useRouter: () => router,
  useSearchParams: () => useSyncExternalStore(nav.current!.subscribe, nav.current!.getParams),
  usePathname: () => '/knowledge-base',
}));

const api = vi.hoisted(() => ({
  hub: {
    getNavigationNodes: vi.fn(),
    loadFolderData: vi.fn(),
    getAllRootItems: vi.fn(),
    getNodeChildren: vi.fn(),
    searchNodes: vi.fn(),
  },
  kb: {
    getUploadLimits: vi.fn(),
    createKnowledgeBase: vi.fn(),
    createFolder: vi.fn(),
    renameKnowledgeBase: vi.fn(),
    renameNode: vi.fn(),
    renameRecord: vi.fn(),
    renameFolder: vi.fn(),
    deleteNode: vi.fn(),
    streamUpload: vi.fn(),
    getRecordDetails: vi.fn(),
    getRecordDetailsForOpen: vi.fn(),
    streamRecord: vi.fn(),
    streamDownloadRecord: vi.fn(),
    reindexItem: vi.fn(),
    reindexRecordGroup: vi.fn(),
    reindexKnowledgeBase: vi.fn(),
    moveItem: vi.fn(),
    replaceRecord: vi.fn(),
    bulkReindex: vi.fn(),
    bulkDelete: vi.fn(),
    getCollectionStats: vi.fn(),
  },
}));

// Content opens go through the record-content cache; its transport is the faked `streamRecord`.
vi.mock('@/lib/record-content', () => ({
  openRecordContent: (id: string, variant: string) => ({
    promise: api.kb
      .streamRecord(id, variant === 'pdf' ? { convertTo: 'application/pdf' } : undefined)
      .then((blob: Blob) => {
        const url = URL.createObjectURL(blob);
        return { url, blob, mime: blob.type, etag: null, release: () => URL.revokeObjectURL(url) };
      }),
    leave: () => {},
  }),
  // Records whose whole copy the cache would hand out with no request.
  hasReusableRecordContent: (id: string) => ranges.held.has(id),
}));

type FakeRangeSource = { length: number; destroy: ReturnType<typeof vi.fn>; forViewer: ReturnType<typeof vi.fn> };
// Opening by byte ranges: `answer` says whether the first range came back partial; `gate` holds it until resolved.
const ranges = vi.hoisted(() => ({
  held: new Set<string>(),
  answer: 'range' as 'range' | 'whole',
  gate: null as Promise<void> | null,
  opened: [] as Array<{ recordId: string; onFallback?: (reason: 'whole-body') => void; source: FakeRangeSource }>,
}));
vi.mock('@/lib/record-content/pdf-range-transport', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/record-content/pdf-range-transport')>()),
  openRecordRange: vi.fn(async (options: { recordId: string; onFallback?: (reason: 'whole-body') => void }) => {
    const source: FakeRangeSource = { length: 534 * 1024 * 1024, destroy: vi.fn(), forViewer: vi.fn() };
    ranges.opened.push({ recordId: options.recordId, onFallback: options.onFallback, source });
    if (ranges.gate) await ranges.gate;
    return ranges.answer === 'range'
      ? { mode: 'range', transport: source, etag: '"v1"', length: source.length }
      : { mode: 'whole' };
  }),
}));

vi.mock('../api', async () => {
  const { pagedByCursor } = await import('./kb-page-harness');
  return {
    KnowledgeHubApi: {
      ...api.hub,
      getNavigationNodes: pagedByCursor(api.hub.getNavigationNodes, 0),
      getNodeChildren: pagedByCursor(api.hub.getNodeChildren, 2),
    },
    KnowledgeBaseApi: {
      ...api.kb,
      getRecordDetailsForOpen: async (...args: unknown[]) => ({
        details: await (api.kb.getRecordDetails as (...a: unknown[]) => Promise<unknown>)(...args),
        grant: null,
      }),
    },
    forgetPendingNodeChildrenRequests: () => {},
  };
});

const permissions = vi.hoisted(() => ({ denied: new Set<string>() }));
// @/config imports the collection views itself, so views loaded while the partial mock below
// resolves bind to the real permission hook; mock the collection hook they read it through.
vi.mock('../hooks/use-collection-group-permissions', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../hooks/use-collection-group-permissions')>()),
  useCollectionGroupPermissions: () => ({
    canEdit: !permissions.denied.has('editCollection'),
    canDelete: !permissions.denied.has('deleteCollection'),
    canManageSync: !permissions.denied.has('manageConnectorSync'),
  }),
}));
// Records what the page hands to the extension slots, so the tests can check the wiring.
const slots = vi.hoisted(() => ({
  hookArgs: [] as Array<string | null>,
  extras: {
    panel: null as unknown,
    onUploadStart: undefined as undefined | (() => void),
    onFileSucceeded: undefined as undefined | ((recordId: string) => void),
    onUploadEnd: undefined as undefined | (() => void),
  },
  selection: { props: null as null | { selectedItems: Array<{ id: string }>; onChanged?: () => void } },
}));
// Hooks the page renders outside its own api (speech capabilities, web search and
// connector lookups) import the live client from @/lib/api. With no server it fails,
// the client toasts "Connection error", and the tests that forbid an error toast
// fail whenever that lands first. Their requests stay pending here, as on a slow network.
vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>();
  const pending = () => new Promise<never>(() => {});
  const offline = { get: pending, post: pending, put: pending, patch: pending, delete: pending, request: pending };
  return { ...actual, apiClient: offline, apiClientDefault: offline };
});
vi.mock('@/config', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/config')>();
  return {
    ...actual,
    // The page reaches the extension slots through this module, so they are replaced here.
    useKbUploadExtras: (kbId: string | null) => {
      slots.hookArgs.push(kbId);
      return slots.extras;
    },
    // An edition that registers extra listing parameters; `extraEdition` says whether they are in use yet.
    useListingExtraKeys: () => {
      const state = useSyncExternalStore(extraEdition.subscribe, extraEdition.get);
      return state;
    },
    // As they are: this file's extras are not an edition's real ones.
    normalizeListingExtras: (bag: Record<string, string> | undefined) => (extraEdition.normalize ? extraEdition.normalize(bag) : bag),
    interpretExtraListing: (input: unknown) => extraEdition.interpret?.(input) ?? null,
    SelectionActionBar: (props: React.ComponentProps<typeof actual.SelectionActionBar>) => {
      slots.selection.props =
        props.selectedCount > 0 ? { selectedItems: (props.selectedItems ?? []) as Array<{ id: string }>, onChanged: props.onChanged } : null;
      return <actual.SelectionActionBar {...props} />;
    },
    // Keep the real collection views, but do not wire the real auth client.
    // A live client calls /api/v1/connectors with no token, toasts that failure,
    // and the reindex "Try again" test then clicks the wrong error toast.
    // The store is state, not the auth client; chat state reads the signed-in user through it.
    useAuthStore: (await import('@/lib/store/auth-store')).useAuthStore,
    logoutAndRedirect: undefined,
    logoutFromWorkspaceMenu: undefined,
    apiClient: undefined,
    apiClientDefault: undefined,
    useUserPermission: (key: string) => !permissions.denied.has(key),
    PermissionLockIcon: () => <span>Locked</span>,
    usePermissionDeniedDialog: () => ({
      openDenied: () => {},
      guard: <A extends unknown[], R>(_allowed: boolean, fn: (...args: A) => R) => fn,
      dialog: null,
    }),
  };
});

// The chat composer at the foot of the page reads the org's models and whether web search is set up when it
// mounts. No case here answers those reads, and a failed one shows an error toast of its own.
vi.mock('@/chat/hooks/use-web-search-configured', () => ({
  useWebSearchConfigured: () => null,
  useWebSearchSwitchedOff: () => false,
  useWebSearchOrgOff: () => false,
}));
vi.mock('@/chat/utils/fetch-models-for-context', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/chat/utils/fetch-models-for-context')>()),
  fetchModelsForContext: async () => [],
}));

vi.mock('@/app/components/ui/lottie-loader', () => ({
  LottieLoader: ({ label }: { label?: string }) => <div role="status">{label ?? 'Loading'}</div>,
}));

vi.mock('@/app/components/file-preview', () => ({
  FilePreviewSidebar: ({
    file,
    isLoading,
    error,
    onOpenChange,
    onChat,
  }: {
    file: { name: string; url: string; rangeSource?: unknown };
    isLoading?: boolean;
    error?: string;
    onOpenChange: (open: boolean) => void;
    onChat?: () => void;
  }) => (
    <section aria-label="File preview">
      <h2>{file.name}</h2>
      {isLoading && <p>Loading preview</p>}
      {error && <p role="alert">{error}</p>}
      {file.url && <p>Showing {file.url}</p>}
      {file.rangeSource && <p>Showing pages by range</p>}
      {onChat && <button onClick={onChat}>Chat</button>}
      <button onClick={() => onOpenChange(false)}>Close preview</button>
    </section>
  ),
  FilePreviewFullscreen: () => null,
}));

vi.mock('@/app/components/share', () => ({
  ShareHeaderGroup: ({ onShareClick }: { onShareClick: () => void }) => (
    <button onClick={onShareClick}>Share</button>
  ),
  ShareSidebar: ({ open }: { open: boolean }) => (open ? <aside aria-label="Share collection" /> : null),
}));

vi.mock('../publications/publications-panel', () => ({
  PublicationsPanel: ({ open, kbId }: { open: boolean; kbId: string }) =>
    open ? <aside aria-label={`Publications of ${kbId}`} /> : null,
}));

const share = vi.hoisted(() => ({ getSharedMembers: vi.fn() }));
vi.mock('../share-adapter', () => ({
  createKBShareAdapter: () => ({ getSharedMembers: share.getSharedMembers }),
}));

vi.mock('../components/collection-stats-panel', () => ({ CollectionStatsPanel: () => null }));

const upload = vi.hoisted(() => ({ items: [] as unknown[] }));
vi.mock('../components', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../components')>();
  return {
    ...actual,
    UploadDataSidebar: ({ open, onSave }: { open: boolean; onSave: (items: never[]) => void }) =>
      open ? <button onClick={() => onSave(upload.items as never[])}>Upload chosen files</button> : null,
    MoveFolderSidebar: ({
      open,
      onMove,
      onExpand,
    }: {
      open: boolean;
      onMove: (parentId: string) => void;
      onExpand?: (nodeId: string) => Promise<void>;
    }) =>
      open ? (
        <div>
          <button onClick={() => onMove('folder-archive')}>Move into Archive</button>
          <button onClick={() => void onExpand?.('kb-eng')}>Open Engineering in the move dialog</button>
        </div>
      ) : null,
    ReplaceFileDialog: ({
      open,
      item,
      onReplace,
    }: {
      open: boolean;
      item: { name: string } | null;
      onReplace: (item: unknown, file: File) => void;
    }) =>
      open && item ? (
        <button onClick={() => onReplace(item, new File(['v2'], 'spec-v2.pdf'))}>Replace with spec-v2.pdf</button>
      ) : null,
  };
});

let pushState: { mockRestore: () => void } | null = null;
let replaceState: { mockRestore: () => void } | null = null;

beforeEach(() => {
  installBrowserShims();
  slots.hookArgs.length = 0;
  slots.extras = { panel: null, onUploadStart: undefined, onFileSucceeded: undefined, onUploadEnd: undefined };
  slots.selection.props = null;
  usePendingChatStore.setState({ pending: null });
  nav.current = createNavigation();
  router.push.mockImplementation((url: string) => nav.current!.setUrl(url));
  router.replace.mockImplementation((url: string) => nav.current!.setUrl(url));
  // Navigation inside the page writes the address with history.pushState, which
  // Next mirrors into useSearchParams; this harness does the same.
  pushState = vi.spyOn(window.history, 'pushState').mockImplementation((_state, _unused, url) => {
    if (url != null) nav.current!.setUrl(String(url));
  });
  replaceState = vi.spyOn(window.history, 'replaceState').mockImplementation((_state, _unused, url) => {
    if (url != null) nav.current!.setUrl(String(url));
  });
  permissions.denied.clear();
  ranges.held.clear();
  ranges.answer = 'range';
  ranges.gate = null;
  ranges.opened.length = 0;
  extraEdition.set(extraEdition.NONE);
  extraEdition.interpret = null;
  extraEdition.normalize = null;
  // Loads a previous test left in flight must not leak into this one.
  resetKnowledgeBaseSession();
  useKnowledgeBaseStore.setState(useKnowledgeBaseStore.getInitialState(), true);
  useToastStore.setState({ toasts: [] });
  useUploadStore.setState(useUploadStore.getInitialState(), true);
  useFeatureFlagsStore.setState({ flags: {} });
  api.kb.getUploadLimits.mockResolvedValue({ maxFileSizeBytes: 5 * 1024 * 1024 });
  api.hub.getNodeChildren.mockResolvedValue(hubResponse([]));
  share.getSharedMembers.mockResolvedValue([]);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  pushState?.mockRestore();
  replaceState?.mockRestore();
});

function sidebarIds() {
  const tree = useKnowledgeBaseStore.getState().categorizedNodes;
  return [...(tree?.shared ?? []), ...(tree?.private ?? [])].map((n) => n.id);
}

function engineeringChildIds() {
  const tree = useKnowledgeBaseStore.getState().categorizedNodes;
  const node = [...(tree?.shared ?? []), ...(tree?.private ?? [])].find((n) => n.id === 'kb-eng');
  return (node?.children ?? []).map((c) => c.id);
}

function childIdsOf(id: string) {
  const tree = useKnowledgeBaseStore.getState().categorizedNodes;
  const find = (nodes: EnhancedFolderTreeNode[]): EnhancedFolderTreeNode | undefined => {
    for (const n of nodes) {
      if (n.id === id) return n;
      const hit = find(n.children as EnhancedFolderTreeNode[]);
      if (hit) return hit;
    }
    return undefined;
  };
  return (find([...(tree?.shared ?? []), ...(tree?.private ?? [])])?.children ?? []).map((c) => c.id);
}

function toastTexts() {
  return useToastStore.getState().toasts.map((t) => [t.title, t.description].filter(Boolean).join(' — '));
}

const ENGINEERING = collection('kb-eng', 'Engineering');
const SALES = collection('kb-sales', 'Sales');

const DESIGNS = hubNode({ id: 'folder-designs', name: 'Designs', nodeType: 'folder', parentId: 'kb-eng', hasChildren: true });
const SPEC = hubNode({
  id: 'rec-spec',
  name: 'spec.pdf',
  nodeType: 'record',
  parentId: 'kb-eng',
  mimeType: 'application/pdf',
  extension: 'pdf',
  sizeInBytes: 2048,
  indexingStatus: 'COMPLETED',
});
const NOTES = hubNode({
  id: 'rec-notes',
  name: 'notes.txt',
  nodeType: 'record',
  parentId: 'kb-eng',
  mimeType: 'text/plain',
  extension: 'txt',
  indexingStatus: 'FAILED',
});

const ENGINEERING_TRAIL = [{ id: 'kb-eng', name: 'Engineering', nodeType: 'app' }];

function engineeringContents(items = [DESIGNS, SPEC, NOTES]) {
  return folderResponse({ id: 'kb-eng', name: 'Engineering', nodeType: 'app' }, ENGINEERING_TRAIL, items);
}

function withCollections(list = [ENGINEERING, SALES]) {
  api.hub.searchNodes.mockResolvedValue(hubResponse([]));
  api.hub.getNavigationNodes.mockResolvedValue(hubResponse(list));
}

function openAt(url: string) {
  nav.current!.reset(url);
  return renderInTheme(<KnowledgeBasePage />);
}

function currentUrl() {
  return nav.current!.getParams().toString();
}

async function openEngineering(items = [DESIGNS, SPEC, NOTES]) {
  withCollections();
  api.hub.loadFolderData.mockResolvedValue(engineeringContents(items));
  openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
  if (items.length > 0) await screen.findByRole('row', { name: items[0].name });
  else await screen.findByText('Engineering is empty');
}

function typeInto(element: HTMLElement, value: string) {
  fireEvent.change(element, { target: { value } });
}

async function chooseFromNewMenu(label: string) {
  const trigger = screen.getByTestId('new-dropdown-trigger');
  await act(async () => {
    fireEvent.keyDown(trigger, { key: 'Enter' });
  });
  fireEvent.click(await screen.findByRole('menuitem', { name: new RegExp(`${label}$`) }));
}

async function chooseRowAction(rowName: string, action: string) {
  const menu = await openRowMenu(rowName);
  fireEvent.click(within(menu).getByRole('menuitem', { name: new RegExp(`${action}$`) }));
}

describe('Knowledge base page — collections list', () => {
  it('lists every collection the user has when none is open', async () => {
    withCollections();
    openAt('/knowledge-base');

    expect(await screen.findByRole('row', { name: 'Engineering' })).toBeTruthy();
    expect(row('Sales')).toBeTruthy();
  });

  it('opens a collection when its row is clicked', async () => {
    withCollections();
    api.hub.loadFolderData.mockResolvedValue(engineeringContents());
    openAt('/knowledge-base');

    fireEvent.click(await screen.findByRole('row', { name: 'Engineering' }));

    expect(await screen.findByRole('row', { name: 'spec.pdf' })).toBeTruthy();
    expect(currentUrl()).toContain('nodeId=kb-eng');
    expect(api.hub.loadFolderData).toHaveBeenCalledWith('app', 'kb-eng', expect.any(Object), expect.any(Object));
  });

  it('invites a user with no collections to create one, then opens the new collection', async () => {
    api.hub.getNavigationNodes.mockResolvedValue(hubResponse([]));
    api.kb.createKnowledgeBase.mockResolvedValue({ id: 'kb-new', name: 'Handbook' });
    openAt('/knowledge-base');

    expect(await screen.findByText('No collections available')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /Create collection/ }));

    const dialog = await screen.findByRole('dialog');
    typeInto(within(dialog).getByPlaceholderText('e.g. Engineering'), '  Handbook  ');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create' }));

    await waitFor(() => expect(api.kb.createKnowledgeBase).toHaveBeenCalledWith('Handbook', ''));
    await waitFor(() => expect(currentUrl()).toContain('nodeId=kb-new'));
  });

  it('hides the create button from someone who may not create collections', async () => {
    permissions.denied.add('createCollection');
    api.hub.getNavigationNodes.mockResolvedValue(hubResponse([]));
    openAt('/knowledge-base');

    expect(await screen.findByText('No collections available')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Create collection/ })).toBeNull();
  });

  it('tells the user when the collections could not be loaded', async () => {
    api.hub.getNavigationNodes.mockRejectedValue(new Error('socket hang up'));
    openAt('/knowledge-base');

    await waitFor(() =>
      expect(toastTexts()).toContain('Failed to load Collections — Could not load collections. Please refresh the page.'),
    );
  });

  it('offers to try again, and never says there are none, when the collections could not be loaded', async () => {
    api.hub.getNavigationNodes.mockRejectedValue({ type: 'RATE_LIMITED', message: 'Too many requests.', statusCode: 429 });
    openAt('/knowledge-base');

    const retry = await screen.findByRole('button', { name: /Try again/ });
    expect(screen.getByRole('alert').textContent).toContain("We couldn't load your collections.");
    expect(screen.queryByText('No collections available')).toBeNull();

    api.hub.getNavigationNodes.mockResolvedValue(hubResponse([ENGINEERING, SALES]));
    fireEvent.click(retry);
    expect(await screen.findByRole('row', { name: 'Engineering' })).toBeTruthy();
  });
});

describe('Knowledge base page — the list to assistive tech (QAFINAL-FU-AXE)', () => {
  it('KBAXE-1: is a table of rows of cells under named column headers, with every control named', async () => {
    await openEngineering();
    const table = screen.getByRole('table');
    expect(within(table).getAllByRole('columnheader').length).toBeGreaterThan(1);
    expect(within(row('spec.pdf')).getAllByRole('cell').length).toBeGreaterThan(1);
    expect(within(row('spec.pdf')).getByRole('checkbox', { name: 'Select spec.pdf' })).toBeTruthy();
    expect(screen.getByRole('checkbox', { name: 'Select all' })).toBeTruthy();
    // The rules the UX captures' axe pass found broken here; colour contrast needs a browser, so the captures keep it.
    const result = await axe.run(document.body, {
      runOnly: { type: 'rule', values: ['aria-required-children', 'aria-required-parent', 'button-name', 'label', 'nested-interactive'] },
    });
    expect(result.violations.map((v) => `${v.id}: ${v.nodes.map((n) => `${n.html.slice(0, 120)} ${n.failureSummary}`).join(' | ')}`)).toEqual([]);
  });
});

describe('Knowledge base page — inside a collection', () => {
  it('says a collection is still being prepared, asks again by itself and then lists its items', async () => {
    withCollections();
    // Preparing for every request in the first 1.5 s: the rows can only come from the page asking again by itself (after 2 s).
    const start = Date.now();
    api.hub.loadFolderData.mockImplementation(async () =>
      Date.now() - start < 1_500 ? { ...engineeringContents([]), preparing: true } : engineeringContents(),
    );
    openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');

    expect(await screen.findByText(/Preparing this source/)).toBeTruthy();
    expect(screen.queryByText('No collection selected')).toBeNull();      // rows are coming, not missing
    expect(screen.getByRole('status', { name: /Preparing this source/ })).toBeTruthy();
    expect(await screen.findByRole('row', { name: 'spec.pdf' }, { timeout: 6_000 })).toBeTruthy();
    expect(screen.queryByText(/Preparing this source/)).toBeNull();
  });

  describe('a retry of a source still being prepared stops once the user leaves it', () => {
    const DEAL = hubNode({ id: 'rec-deal', name: 'deal.pdf', parentId: 'kb-sales' });
    const salesContents = () =>
      folderResponse({ id: 'kb-sales', name: 'Sales', nodeType: 'app' }, [{ id: 'kb-sales', name: 'Sales', nodeType: 'app' }], [DEAL]);
    const engineeringCalls = () => api.hub.loadFolderData.mock.calls.filter(([, id]) => id === 'kb-eng').length;
    // Past the first retry's wait (2 s), so a retry that was not cancelled has fired.
    const pastTheFirstRetry = () => act(() => new Promise((resolve) => setTimeout(resolve, 2_600)));

    beforeEach(() => {
      withCollections();
      api.hub.loadFolderData.mockImplementation(async (_type: string, id: string) =>
        id === 'kb-eng' ? { ...engineeringContents([]), preparing: true } : salesContents(),
      );
    });

    it('asks nothing more for a collection the user has left for the collections list, and leaves the list alone', async () => {
      openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
      await screen.findByText(/Preparing this source/);
      act(() => nav.current!.setUrl('/knowledge-base'));
      await screen.findByRole('row', { name: 'Sales' });
      const asked = engineeringCalls();

      await pastTheFirstRetry();

      expect(engineeringCalls()).toBe(asked);
      expect(row('Sales')).toBeTruthy();
      expect(screen.queryByText(/Preparing this source/)).toBeNull();
    });

    it('asks nothing more for a collection the user has left for another one', async () => {
      openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
      await screen.findByText(/Preparing this source/);
      act(() => nav.current!.setUrl('/knowledge-base?nodeType=app&nodeId=kb-sales'));
      await screen.findByRole('row', { name: 'deal.pdf' });
      const asked = engineeringCalls();

      await pastTheFirstRetry();

      expect(engineeringCalls()).toBe(asked);
      expect(row('deal.pdf')).toBeTruthy();
    });

    it('asks nothing more for a collection once the user switches to All records', async () => {
      api.hub.getAllRootItems.mockResolvedValue(hubResponse([DEAL]));
      openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
      await screen.findByText(/Preparing this source/);
      act(() => nav.current!.setUrl('/knowledge-base?view=all-records'));
      await screen.findByRole('row', { name: 'deal.pdf' });
      const asked = engineeringCalls();

      await pastTheFirstRetry();

      expect(engineeringCalls()).toBe(asked);
      expect(row('deal.pdf')).toBeTruthy();
    });

    it('sends no retry scheduled before a newer request of the same collection, so its answer stands', async () => {
      const userAnswers: ((value: unknown) => void)[] = [];
      let phase: 'preparing' | 'user' | 'after' = 'preparing';
      let calls = 0;
      api.hub.loadFolderData.mockImplementation((_type: string, id: string) => {
        if (id !== 'kb-eng') return Promise.resolve(salesContents());
        calls += 1;
        if (phase === 'preparing') return Promise.resolve({ ...engineeringContents([]), preparing: true });
        if (phase === 'user') return new Promise((resolve) => { userAnswers.push(resolve); });      // the user's own request, still in flight when the retry is due
        return Promise.reject(new Error('the retry failed'));
      });
      openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
      await screen.findByText(/Preparing this source/);
      phase = 'user';
      act(() => nav.current!.setUrl('/knowledge-base?nodeType=app&nodeId=kb-eng&from=search'));      // same collection, a new request
      await waitFor(() => expect(userAnswers.length).toBeGreaterThan(0));
      phase = 'after';
      const asked = calls;

      // The page loads twice on open, so the retry pending is the second (4 s after the second answer): wait past it.
      await act(() => new Promise((resolve) => setTimeout(resolve, 4_600)));
      await act(async () => userAnswers.forEach((answer) => answer(engineeringContents())));

      expect(await screen.findByRole('row', { name: 'spec.pdf' })).toBeTruthy();
      expect(calls).toBe(asked);      // the retry scheduled before the user's request was never sent
      expect(screen.queryByText(/Failed to load items/)).toBeNull();
    });

    it('sends no All records retry scheduled before a newer request of the same view, so its answer stands', async () => {
      const userAnswers: ((value: unknown) => void)[] = [];
      let phase: 'preparing' | 'user' | 'after' = 'preparing';
      let calls = 0;
      api.hub.getAllRootItems.mockImplementation(() => {
        calls += 1;
        if (phase === 'preparing') return Promise.resolve(hubResponse([], { preparing: true }));
        if (phase === 'user') return new Promise((resolve) => { userAnswers.push(resolve); });      // the user's own request, still in flight when the retry is due
        return Promise.reject(new Error('the retry failed'));
      });
      openAt('/knowledge-base?view=all-records');
      await screen.findByText(/Preparing this source/);
      phase = 'user';
      fireEvent.click(screen.getByRole('button', { name: /Refresh/ }));      // the same view, a new request
      await waitFor(() => expect(userAnswers.length).toBeGreaterThan(0));
      phase = 'after';
      const asked = calls;

      await act(() => new Promise((resolve) => setTimeout(resolve, 4_600)));      // past any retry the opening loads scheduled
      await act(async () => userAnswers.forEach((answer) => answer(hubResponse([DEAL]))));

      expect(await screen.findByRole('row', { name: 'deal.pdf' })).toBeTruthy();
      expect(calls).toBe(asked);      // the retry scheduled before the user's request was never sent
    });

    it('a retry the user has moved on from opens no more of its path in the sidebar', async () => {
      const X = { id: 'folder-x', name: 'Drafts', nodeType: 'folder' as const };
      const D = { id: 'folder-designs', name: 'Designs', nodeType: 'folder' as const };
      let answers = 0;
      let releaseCollection: (value: unknown) => void = () => {};
      api.hub.loadFolderData.mockImplementation(async (_type: string, id: string) => {
        if (id !== 'folder-x') return salesContents();
        answers += 1;
        return answers <= 2      // both loads of the opening answer that the folder is being prepared; the retry gets it ready
          ? { ...folderResponse(X, [], []), breadcrumbs: [], preparing: true }
          : folderResponse(X, [...ENGINEERING_TRAIL, D, X], [SPEC]);
      });
      api.hub.getNodeChildren.mockImplementation((_type: string, id: string) =>
        id === 'kb-eng' && answers >= 3
          ? new Promise((resolve) => { releaseCollection = resolve; })      // the retry's walk waits on the collection's children
          : Promise.resolve(hubResponse([])),
      );
      openAt('/knowledge-base?nodeType=folder&nodeId=folder-x');
      await screen.findByText(/Preparing this source/);
      await waitFor(() => expect(answers).toBeGreaterThanOrEqual(3), { timeout: 8_000 });      // the retry has its answer and walks its path
      await waitFor(() => expect(api.hub.getNodeChildren.mock.calls.some(([, id]) => id === 'kb-eng')).toBe(true));
      act(() => nav.current!.setUrl('/knowledge-base?nodeType=app&nodeId=kb-sales'));
      await screen.findByRole('row', { name: 'deal.pdf' });

      await act(async () => releaseCollection(hubResponse([hubNode({ ...D, parentId: 'kb-eng', hasChildren: true })])));
      await act(() => new Promise((resolve) => setTimeout(resolve, 200)));

      expect(api.hub.getNodeChildren.mock.calls.some(([, id]) => id === 'folder-designs')).toBe(false);
      expect(useKnowledgeBaseStore.getState().expandedFolders['folder-designs']).toBeFalsy();
    });

    it('asks nothing more for All records once the user leaves it', async () => {
      api.hub.getAllRootItems.mockResolvedValue(hubResponse([], { preparing: true }));
      openAt('/knowledge-base?view=all-records');
      await screen.findByText(/Preparing this source/);
      act(() => nav.current!.setUrl('/knowledge-base?nodeType=app&nodeId=kb-sales'));
      await screen.findByRole('row', { name: 'deal.pdf' });
      const asked = api.hub.getAllRootItems.mock.calls.length;

      await pastTheFirstRetry();

      expect(api.hub.getAllRootItems.mock.calls.length).toBe(asked);
      expect(row('deal.pdf')).toBeTruthy();
    });
  });

  it('shows the collection name in the breadcrumb and every item in it', async () => {
    await openEngineering();

    expect(screen.getAllByText('Engineering').length).toBeGreaterThan(0);
    expect(row('Designs')).toBeTruthy();
    expect(row('spec.pdf')).toBeTruthy();
    expect(row('notes.txt')).toBeTruthy();
  });

  it('opens a folder when clicked and goes back through the breadcrumb', async () => {
    await openEngineering();
    api.hub.loadFolderData.mockResolvedValue(
      folderResponse(
        { id: 'folder-designs', name: 'Designs', nodeType: 'folder' },
        [...ENGINEERING_TRAIL, { id: 'folder-designs', name: 'Designs', nodeType: 'folder' }],
        [hubNode({ id: 'rec-logo', name: 'logo.png', parentId: 'folder-designs' })],
      ),
    );

    fireEvent.click(row('Designs'));
    expect(await screen.findByRole('row', { name: 'logo.png' })).toBeTruthy();
    expect(currentUrl()).toContain('nodeId=folder-designs');

    api.hub.loadFolderData.mockResolvedValue(engineeringContents());
    fireEvent.click(screen.getByText('Engineering'));
    expect(await screen.findByRole('row', { name: 'spec.pdf' })).toBeTruthy();
    expect(currentUrl()).toContain('nodeId=kb-eng');
  });

  it('keeps the place the user went to last when an earlier folder answers after it', async () => {
    await openEngineering();
    let answerDesigns: (value: unknown) => void = () => {};
    api.hub.loadFolderData.mockImplementation((_type: string, id: string) =>
      id === 'folder-designs'
        ? new Promise((resolve) => {
            answerDesigns = resolve;
          })
        : Promise.resolve(engineeringContents([SPEC])),
    );

    fireEvent.click(row('Designs'));
    await waitFor(() => expect(currentUrl()).toContain('nodeId=folder-designs'));
    act(() => nav.current!.setUrl('/knowledge-base?nodeType=app&nodeId=kb-eng'));
    await waitFor(() => expect(queryRow('Designs')).toBeNull());
    expect(row('spec.pdf')).toBeTruthy();

    await act(async () => {
      answerDesigns(
        folderResponse(
          { id: 'folder-designs', name: 'Designs', nodeType: 'folder' },
          [...ENGINEERING_TRAIL, { id: 'folder-designs', name: 'Designs', nodeType: 'folder' }],
          [hubNode({ id: 'rec-logo', name: 'logo.png', parentId: 'folder-designs' })],
        ),
      );
    });

    expect(queryRow('logo.png')).toBeNull();
    expect(row('spec.pdf')).toBeTruthy();
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('offers to add files to an empty collection', async () => {
    await openEngineering([]);

    expect(screen.getByText('Add your files or folders')).toBeTruthy();
    expect(screen.getByRole('button', { name: /Create folder/ })).toBeTruthy();
    expect(screen.getByRole('button', { name: /Upload/ })).toBeTruthy();
  });

  it('creates a folder in the open collection from the New menu', async () => {
    await openEngineering();
    api.kb.createFolder.mockResolvedValue({ id: 'folder-new' });

    await chooseFromNewMenu('New folder');
    const dialog = await screen.findByRole('dialog');
    typeInto(within(dialog).getByPlaceholderText('e.g. Engineering'), 'Roadmaps');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create' }));

    await waitFor(() => expect(api.kb.createFolder).toHaveBeenCalledWith('kb-eng', 'Roadmaps', '', null));
    await waitFor(() => expect(toastTexts()).toContain('Folder created successfully — "Roadmaps" has been created'));
  });

  it('renames a file in place and keeps its extension', async () => {
    await openEngineering();
    api.kb.renameRecord.mockResolvedValue({});

    fireEvent.click(within(row('spec.pdf')).getByText('spec.pdf'));
    const input = within(row('spec.pdf')).getByRole('textbox');
    typeInto(input, 'requirements');
    fireEvent.keyDown(input, { key: 'Enter' });

    await waitFor(() => expect(api.kb.renameRecord).toHaveBeenCalledWith('rec-spec', 'requirements.pdf'));
    await waitFor(() => expect(toastTexts()).toContain('Renamed successfully — Renamed to "requirements.pdf"'));
  });

  it('gives the focus back to the row after a rename, saved or left with Escape', async () => {
    await openEngineering();
    api.kb.renameRecord.mockImplementation(async () => {
      api.hub.loadFolderData.mockResolvedValue(engineeringContents([DESIGNS, { ...SPEC, name: 'requirements.pdf' }, NOTES]));
      return {};
    });

    fireEvent.click(within(row('spec.pdf')).getByText('spec.pdf'));
    fireEvent.keyDown(within(row('spec.pdf')).getByRole('textbox'), { key: 'Escape' });
    await waitFor(() => expect(document.activeElement).toBe(row('spec.pdf')));

    fireEvent.click(within(row('spec.pdf')).getByText('spec.pdf'));
    const input = within(row('spec.pdf')).getByRole('textbox');
    typeInto(input, 'requirements');
    fireEvent.keyDown(input, { key: 'Enter' });
    await screen.findByRole('row', { name: 'requirements.pdf' });
    await waitFor(() => expect(document.activeElement).toBe(row('requirements.pdf')));
  });

  it('renames the open collection from its breadcrumb', async () => {
    await openEngineering();
    api.kb.renameKnowledgeBase.mockResolvedValue({});

    fireEvent.click(screen.getByText('Engineering'));
    const input = await screen.findByDisplayValue('Engineering');
    typeInto(input, 'Platform');
    fireEvent.keyDown(input, { key: 'Enter' });

    await waitFor(() => expect(api.kb.renameKnowledgeBase).toHaveBeenCalledWith('kb-eng', 'Platform'));
  });

  it('deletes a file only after the user types the confirmation word', async () => {
    await openEngineering();
    api.kb.deleteNode.mockImplementation(async () => {
      api.hub.loadFolderData.mockResolvedValue(engineeringContents([DESIGNS, NOTES]));
      return {};
    });

    await chooseRowAction('spec.pdf', 'Delete');
    const dialog = await screen.findByRole('dialog');
    expect(
      within(dialog).getByText(
        "'spec.pdf' will be deleted from this collection. Answers that used it will be removed. You can ask those questions again.",
      ),
    ).toBeTruthy();
    const confirm = within(dialog).getByRole('button', { name: 'Delete' });
    expect((confirm as HTMLButtonElement).disabled).toBe(true);

    typeInto(within(dialog).getByRole('textbox'), 'DELETE');
    fireEvent.click(confirm);

    await waitFor(() =>
      expect(api.kb.deleteNode).toHaveBeenCalledWith({ nodeId: 'rec-spec', nodeType: 'record', rootKbId: 'kb-eng' }),
    );
    await waitFor(() => expect(queryRow('spec.pdf')).toBeNull());
    // The keyboard goes on at the row that took its place.
    await waitFor(() => expect(document.activeElement).toBe(row('notes.txt')));
  });

  it('searches inside the collection and clears the search on close', async () => {
    await openEngineering();
    api.hub.loadFolderData.mockClear();

    fireEvent.click(screen.getByRole('button', { name: /Find/ }));
    typeInto(screen.getByPlaceholderText('eg: Sales Docs'), 'spec');

    await waitFor(() =>
      expect(api.hub.loadFolderData).toHaveBeenCalledWith(
        'app',
        'kb-eng',
        expect.objectContaining({ q: 'spec' }),
        expect.any(Object),
      ),
    );
    expect(await screen.findByText('Search results')).toBeTruthy();
  });

  describe('Analytics', () => {
    const analytics = () => screen.queryByRole('button', { name: /Analytics/ });
    const panel = () => useKnowledgeBaseStore.getState().collectionStatsPanel;
    const CONNECTOR = { id: 'conn-1', name: 'my-repo [4eacf7e0e4]', nodeType: 'app', subType: 'Local Repository' };
    const GROUP = hubNode({ id: 'rg-1', name: 'my-repo', nodeType: 'recordGroup', parentId: 'conn-1', origin: 'CONNECTOR', hasChildren: true });

    it('opens the stats of a collection from its root', async () => {
      await openEngineering();
      fireEvent.click(analytics()!);
      expect(panel()).toEqual({ open: true, collectionId: 'kb-eng', collectionName: 'Engineering' });
    });

    it('is offered at the root of a connector, and reports on the connector', async () => {
      withCollections([ENGINEERING, hubNode({ ...CONNECTOR, origin: 'CONNECTOR', connector: 'Local Repository', hasChildren: true })]);
      api.hub.loadFolderData.mockResolvedValue(folderResponse(CONNECTOR, [CONNECTOR], [GROUP]));
      openAt('/knowledge-base?nodeType=app&nodeId=conn-1');
      await screen.findByRole('row', { name: GROUP.name });
      fireEvent.click(analytics()!);
      expect(panel()).toEqual({ open: true, collectionId: 'conn-1', collectionName: CONNECTOR.name });
    });

    it('inside a connector reports on the connector, not on the record group under it', async () => {
      const folder = { id: 'f-1', name: 'base', nodeType: 'folder' };
      withCollections([ENGINEERING, hubNode({ ...CONNECTOR, origin: 'CONNECTOR', connector: 'Local Repository', hasChildren: true })]);
      api.hub.loadFolderData.mockResolvedValue(
        folderResponse(folder, [CONNECTOR, { id: 'rg-1', name: 'my-repo', nodeType: 'recordGroup' }, folder], [
          hubNode({ id: 'rec-a', name: 'a.cc', parentId: 'f-1', origin: 'CONNECTOR' }),
        ]),
      );
      openAt('/knowledge-base?nodeType=folder&nodeId=f-1');
      await screen.findByRole('row', { name: 'a.cc' });
      fireEvent.click(analytics()!);
      expect(panel().collectionId).toBe('conn-1');
    });

    it('is offered at a collection root before the sidebar has listed the collections', async () => {
      api.hub.getNavigationNodes.mockImplementation(() => new Promise(() => {}));
      api.hub.loadFolderData.mockResolvedValue(engineeringContents([SPEC]));
      openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
      await screen.findByRole('row', { name: SPEC.name });
      expect(analytics()).toBeTruthy();
    });
  });

  it('offers no Recently deleted page: deleting from a collection is permanent', async () => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_SOFT_DELETE: true } });
    withCollections();
    api.hub.loadFolderData.mockResolvedValue(
      folderResponse({ id: 'kb-eng', name: 'Engineering', nodeType: 'app' }, ENGINEERING_TRAIL, [SPEC], {
        permissions: { ...OWNER_PERMISSIONS, collectionRole: 'OWNER' },
      }),
    );
    openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
    await screen.findByRole('row', { name: SPEC.name });

    expect(screen.queryByRole('button', { name: /Recently deleted/ })).toBeNull();
  });

  it('reloads the collection when Refresh is clicked', async () => {
    await openEngineering();
    api.hub.loadFolderData.mockClear();

    fireEvent.click(screen.getByRole('button', { name: /Refresh/ }));

    await waitFor(() => expect(api.hub.loadFolderData).toHaveBeenCalledTimes(1));
    expect(await screen.findByRole('row', { name: 'spec.pdf' })).toBeTruthy();
  });

  it('keeps the rows when Refresh fails, and says so in their place when another listing does', async () => {
    await openEngineering();
    const loaded = api.hub.loadFolderData.getMockImplementation();
    api.hub.loadFolderData.mockClear();
    api.hub.loadFolderData.mockRejectedValue({ type: 'SERVER_ERROR', message: 'down', statusCode: 500 });

    fireEvent.click(screen.getByRole('button', { name: /Refresh/ }));
    await waitFor(() => expect(api.hub.loadFolderData).toHaveBeenCalledTimes(1));
    expect(await screen.findByRole('row', { name: 'spec.pdf' })).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();

    act(() => useKnowledgeBaseStore.getState().setSearchQuery('other'));
    const retry = await screen.findByRole('button', { name: /Try again/ });
    expect(screen.queryByRole('row', { name: 'spec.pdf' })).toBeNull();
    api.hub.loadFolderData.mockImplementation(loaded!);
    fireEvent.click(retry);
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
  });

  it.each([
    ['too large', 422],
    ['no longer allowed', 403],
  ])('refused as %s, the list of collections gives way to the reason, and a later failure does not bring it back', async (_why, statusCode) => {
    let failure: object | null = null;
    api.hub.getNavigationNodes.mockImplementation(async () => {
      if (failure) throw failure;
      return hubResponse([ENGINEERING, SALES]);
    });
    openAt('/knowledge-base');
    await screen.findByRole('row', { name: 'Engineering' });

    failure = { type: 'VALIDATION_ERROR', message: 'Refused.', statusCode };
    fireEvent.click(screen.getByRole('button', { name: /Refresh/ }));
    const retry = await screen.findByRole('button', { name: /Try again/ });
    expect(screen.queryByRole('row', { name: 'Engineering' })).toBeNull();

    failure = { type: 'SERVER_ERROR', message: 'down', statusCode: 500 };
    const calls = api.hub.getNavigationNodes.mock.calls.length;
    fireEvent.click(retry);
    await waitFor(() => expect(api.hub.getNavigationNodes.mock.calls.length).toBeGreaterThan(calls));
    expect(await screen.findByRole('button', { name: /Try again/ })).toBeTruthy();
    expect(screen.queryByRole('row', { name: 'Engineering' })).toBeNull();
  });

  it('says why an open collection is refused as too large, and offers no Try again, which could not help', async () => {
    withCollections([ENGINEERING]);
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const reason = 'This folder has too many items to list. Narrow it with a filter.';
    api.hub.loadFolderData.mockRejectedValue(serverRefusal(422, nodeError('HTTP_UNPROCESSABLE_ENTITY', reason)));
    openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
    expect(await screen.findByText(reason)).toBeTruthy();
    expect(screen.queryByText(/Please try again/)).toBeNull();
    expect(screen.queryByRole('button', { name: /Try again/ })).toBeNull();
  });

  it('keeps the search in reach for a collection refused as too large, whose message says to use it', async () => {
    withCollections([ENGINEERING]);
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const reason = 'This view has too many records to list at once. Open a folder, or narrow by search.';
    const refuse = async (_type: string, _id: string, params?: { q?: string }) => {
      if (params?.q !== 'spec') throw serverRefusal(422, nodeError('HTTP_UNPROCESSABLE_ENTITY', reason));
      return engineeringContents([SPEC]);
    };
    api.hub.loadFolderData.mockImplementation(refuse);
    openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
    await screen.findByText(reason);
    // Without the open node, New folder would create a collection.
    expect(screen.queryByTestId('new-dropdown-trigger')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: /Find/ }));
    typeInto(screen.getByPlaceholderText('eg: Sales Docs'), 'spec');
    expect(await screen.findByRole('row', { name: 'spec.pdf' })).toBeTruthy();
    expect(screen.queryByText(reason)).toBeNull();
    expect(screen.getByTestId('new-dropdown-trigger')).toBeTruthy();
  });

  it('offers Try again for the collections list after leaving a collection refused as too large', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    api.hub.getNavigationNodes.mockRejectedValue({ type: 'SERVER_ERROR', message: 'down', statusCode: 500 });
    const reason = 'Too many to list.';
    api.hub.loadFolderData.mockRejectedValue(serverRefusal(422, nodeError('HTTP_UNPROCESSABLE_ENTITY', reason)));
    openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
    await screen.findByText(reason);

    act(() => nav.current!.setUrl('/knowledge-base'));
    expect(await screen.findByRole('button', { name: /Try again/ })).toBeTruthy();
    expect(screen.queryByText(reason)).toBeNull();
  });

  it('loads the members of an open collection once, even as the tree fills in', async () => {
    await openEngineering();
    await waitFor(() => expect(share.getSharedMembers).toHaveBeenCalledTimes(1));

    // What the sidebar tree's children fetch does once it lands.
    act(() => {
      useKnowledgeBaseStore.getState().addNodes([
        hubNode({ id: 'folder-late', name: 'Late folder', nodeType: 'folder', parentId: 'kb-eng' }),
      ]);
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(share.getSharedMembers).toHaveBeenCalledTimes(1);
  });

  it('sends a user whose access was removed back to the collections list', async () => {
    withCollections();
    api.hub.loadFolderData.mockRejectedValue({ type: 'AUTHORIZATION_ERROR', message: 'No access', statusCode: 403 });
    openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');

    await waitFor(() => expect(toastTexts()).toContain('You no longer have access to this collection'));
    await waitFor(() => expect(router.push).toHaveBeenCalledWith('/knowledge-base'));
  });

  it('returns to the collections list when the open collection no longer exists', async () => {
    withCollections();
    api.hub.loadFolderData.mockRejectedValue({ type: 'NOT_FOUND', message: 'Gone', statusCode: 404 });
    openAt('/knowledge-base?nodeType=app&nodeId=kb-gone');

    await waitFor(() => expect(currentUrl()).not.toContain('kb-gone'));
    expect(toastTexts()).toEqual([
      "You don't have access to this item — It may have been moved, deleted or restricted. Ask the owner, or open it where it came from if you have the link.",
    ]);
    expect(await screen.findByRole('row', { name: 'Engineering' })).toBeTruthy();
  });
});

describe('Knowledge base page — find in Collections', () => {
  it('lists the collections of that name in front of what is in them, and counts them', async () => {
    const SALES_DECK = hubNode({ id: 'rec-deck', name: 'sales-deck.pdf', nodeType: 'record', parentId: 'kb-eng' });
    withCollections();
    openAt('/knowledge-base');
    await screen.findByRole('row', { name: 'Engineering' });
    api.hub.getNavigationNodes.mockResolvedValue(hubResponse([SALES_DECK]));
    api.hub.searchNodes.mockResolvedValue(hubResponse([SALES]));

    fireEvent.click(screen.getByRole('button', { name: /Find/ }));
    typeInto(screen.getByPlaceholderText('eg: Sales Docs'), 'sales');

    await screen.findByRole('row', { name: 'sales-deck.pdf' });
    expect(screen.getAllByRole('row').map((r) => r.getAttribute('aria-label')).filter(Boolean)).toEqual(['Sales', 'sales-deck.pdf']);
    // The server searches every collection, not only the ones a page of the sidebar has loaded.
    expect(api.hub.searchNodes).toHaveBeenCalledWith(
      expect.objectContaining({ q: 'sales', origins: 'COLLECTION', flattened: false }),
    );
    expect(useKnowledgeBaseStore.getState().collectionsPagination.totalItems).toBe(2);
  });

  it('keeps the search box while a new word is typed after a search without results', async () => {
    api.hub.getNavigationNodes.mockImplementation(async (params: { q?: string }) => hubResponse(params?.q ? [] : [ENGINEERING, SALES]));
    openAt('/knowledge-base');
    await screen.findByRole('row', { name: 'Engineering' });
    fireEvent.click(screen.getByRole('button', { name: /Find/ }));
    const box = screen.getByPlaceholderText('eg: Sales Docs');
    typeInto(box, 'zzzz');
    await waitFor(() => expect(queryRow('Engineering')).toBeNull());

    // One letter is no search yet, and the list is still the empty one.
    api.hub.getNavigationNodes.mockImplementation(() => new Promise(() => {}));
    typeInto(box, 'b');
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(screen.getByPlaceholderText('eg: Sales Docs')).toBe(box);
    expect((box as HTMLInputElement).value).toBe('b');
  });
});

describe('Knowledge base page — failures the user must be able to recover from', () => {
  it('shows a readable message and a Try again button when the collections list fails, and the button loads it', async () => {
    let tableCallFails = true;
    api.hub.getNavigationNodes.mockImplementation(async (params: { nodeTypes?: string }) => {
      if (params?.nodeTypes === 'app' && tableCallFails) {
        throw { type: 'SERVER_ERROR', message: "KeyError: 'origin'", statusCode: 500 };
      }
      return hubResponse([ENGINEERING, SALES]);
    });
    openAt('/knowledge-base');

    const retry = await screen.findByRole('button', { name: /Try again/ });
    expect(screen.queryByText(/KeyError/)).toBeNull();
    expect(screen.getByText("We couldn't load your collections. Check your connection, then select Try again.")).toBeTruthy();

    tableCallFails = false;
    fireEvent.click(retry);
    expect(await screen.findByRole('row', { name: 'Engineering' })).toBeTruthy();
  });

  it('keeps the new-folder dialog open and explains a failure in plain words', async () => {
    await openEngineering();
    api.kb.createFolder.mockRejectedValue({ type: 'SERVER_ERROR', message: "KeyError: 'parentId'", statusCode: 500 });

    await chooseFromNewMenu('New folder');
    const dialog = await screen.findByRole('dialog');
    typeInto(within(dialog).getByPlaceholderText('e.g. Engineering'), 'Roadmaps');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create' }));

    await waitFor(() =>
      expect(toastTexts()).toContain(
        "Failed to create folder — We couldn't create it. Check the name and try again.",
      ),
    );
    expect(screen.getByRole('dialog')).toBeTruthy();
  });

  it("passes on the server's own explanation when a rename is refused", async () => {
    await openEngineering();
    api.kb.renameRecord.mockRejectedValue({
      type: 'CONFLICT',
      message: 'A file with this name already exists in this folder.',
      statusCode: 409,
    });

    fireEvent.click(within(row('spec.pdf')).getByText('spec.pdf'));
    const input = within(row('spec.pdf')).getByRole('textbox');
    typeInto(input, 'notes');
    fireEvent.keyDown(input, { key: 'Enter' });

    await waitFor(() =>
      expect(toastTexts()).toContain('Failed to rename — A file with this name already exists in this folder.'),
    );
  });

  it('explains a failed rename in plain words when the server gives no readable reason', async () => {
    await openEngineering();
    api.kb.renameRecord.mockRejectedValue(new Error('Request failed with status code 500'));

    fireEvent.click(within(row('spec.pdf')).getByText('spec.pdf'));
    const input = within(row('spec.pdf')).getByRole('textbox');
    typeInto(input, 'requirements');
    fireEvent.keyDown(input, { key: 'Enter' });

    await waitFor(() =>
      expect(toastTexts()).toContain("Failed to rename — We couldn't rename it. Please try again in a moment."),
    );
  });

  it('explains a failed download in plain words', async () => {
    await openEngineering();
    api.kb.streamDownloadRecord.mockRejectedValue(new Error('read ECONNRESET'));

    await chooseRowAction('spec.pdf', 'Download');

    await waitFor(() =>
      expect(toastTexts()).toContain(
        "Failed to download — We couldn't download the file. Check your connection and try again.",
      ),
    );
  });

  it('explains a failed move in plain words', async () => {
    await openEngineering();
    api.kb.moveItem.mockRejectedValue(new Error('Error publishing to Kafka topic records'));

    await chooseRowAction('spec.pdf', 'Move');
    fireEvent.click(await screen.findByRole('button', { name: 'Move into Archive' }));

    await waitFor(() =>
      expect(toastTexts()).toContain("Failed to move item — We couldn't move it. Please try again in a moment."),
    );
  });

  it('explains a failed replace in plain words', async () => {
    await openEngineering();
    api.kb.replaceRecord.mockRejectedValue(new Error('Traceback (most recent call last): ...'));

    await chooseRowAction('spec.pdf', 'Replace');
    fireEvent.click(await screen.findByRole('button', { name: 'Replace with spec-v2.pdf' }));

    await waitFor(() =>
      expect(toastTexts()).toContain(
        "Failed to replace file — We couldn't replace the file. Please try again in a moment.",
      ),
    );
  });

  it('does not restore collections when a list request finishes after the last one is gone', async () => {
    const pending: { resolve: (value: unknown) => void; signal?: AbortSignal }[] = [];
    api.hub.getNavigationNodes.mockImplementation((params?: { nodeTypes?: string }, options?: { signal?: AbortSignal }) => {
      if (params?.nodeTypes === 'app') {
        return new Promise((resolve) => {
          pending.push({ resolve, signal: options?.signal });
        });
      }
      return Promise.resolve(hubResponse([ENGINEERING]));
    });
    openAt('/knowledge-base');

    await waitFor(() => expect(pending.length).toBeGreaterThan(0));
    const listRequest = pending[pending.length - 1];

    act(() => {
      useKnowledgeBaseStore.getState().setCategorizedNodes({ shared: [], private: [] });
    });

    expect(listRequest.signal?.aborted).toBe(true);
    expect(useKnowledgeBaseStore.getState().isLoadingTableData).toBe(false);

    await act(async () => {
      listRequest.resolve(hubResponse([ENGINEERING]));
    });

    expect(useKnowledgeBaseStore.getState().tableData).toBeNull();
    expect(screen.queryByRole('row', { name: 'Engineering' })).toBeNull();
  });

  it('after the last collection is deleted, says there are no collections left', async () => {
    api.hub.getNavigationNodes.mockResolvedValue(hubResponse([ENGINEERING]));
    api.kb.deleteNode.mockImplementation(async () => {
      api.hub.getNavigationNodes.mockResolvedValue(hubResponse([]));
      return {};
    });
    openAt('/knowledge-base');

    await screen.findByRole('row', { name: 'Engineering' });
    await chooseRowAction('Engineering', 'Delete');
    const dialog = await screen.findByRole('dialog');
    // A collection is named as one, never as a folder; the agents that use it lose it too, and it is gone for good.
    expect(
      within(dialog).getByText(
        "'Engineering' and everything in it will be permanently deleted. It will also be removed from any agents that use it. This can't be undone. Answers that used it will be removed. You can ask those questions again.",
      ),
    ).toBeTruthy();
    typeInto(within(dialog).getByRole('textbox'), 'DELETE');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));

    await waitFor(() => expect(api.kb.deleteNode).toHaveBeenCalledWith(expect.objectContaining({ nodeId: 'kb-eng', nodeType: 'app' })));
    expect(await screen.findByText('No collections available')).toBeTruthy();
    expect(useKnowledgeBaseStore.getState().categorizedNodes?.private ?? []).toEqual([]);
  });

  it('after the last collection is deleted, says so even when connectors fill the first page of the list', async () => {
    api.hub.getNavigationNodes.mockResolvedValue(hubResponse([ENGINEERING]));
    const connectors = Array.from({ length: 20 }, (_, i) =>
      hubNode({ id: `app-${i}`, name: `Connector ${i}`, nodeType: 'app', origin: 'CONNECTOR', connector: 'DRIVE' }),
    );
    api.kb.deleteNode.mockImplementation(async () => {
      api.hub.getNavigationNodes.mockImplementation(async ({ page }: { page: number }) =>
        hubResponse(page === 1 ? connectors : [], {
          pagination: { page, limit: 20, totalItems: 20, totalPages: 1, hasNext: page === 1, hasPrev: page > 1 },
        }),
      );
      return {};
    });
    openAt('/knowledge-base');

    await screen.findByRole('row', { name: 'Engineering' });
    await chooseRowAction('Engineering', 'Delete');
    const dialog = await screen.findByRole('dialog');
    typeInto(within(dialog).getByRole('textbox'), 'DELETE');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));

    expect(await screen.findByText('No collections available')).toBeTruthy();
    expect(useKnowledgeBaseStore.getState().categorizedNodes?.private ?? []).toEqual([]);
  });

  it('takes the only collection out of the sidebar as soon as it is deleted', async () => {
    api.hub.getNavigationNodes.mockResolvedValue(hubResponse([ENGINEERING]));
    api.kb.deleteNode.mockImplementation(async () => {
      api.hub.getNavigationNodes.mockReturnValue(new Promise(() => {}));
      return {};
    });
    openAt('/knowledge-base');

    await screen.findByRole('row', { name: 'Engineering' });
    await chooseRowAction('Engineering', 'Delete');
    const dialog = await screen.findByRole('dialog');
    typeInto(within(dialog).getByRole('textbox'), 'DELETE');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));

    await waitFor(() => expect(sidebarIds()).toEqual([]));
    expect(useKnowledgeBaseStore.getState().nodes).toEqual([]);
  });

  it('keeps a deleted collection out of the sidebar when reloading the list fails', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    api.hub.getNavigationNodes.mockResolvedValue(hubResponse([ENGINEERING]));
    api.kb.deleteNode.mockImplementation(async () => {
      api.hub.getNavigationNodes.mockImplementation(async ({ page }: { page: number }) => {
        if (page === 2) throw new Error('offline');
        return hubResponse([], {
          pagination: { page, limit: 20, totalItems: 40, totalPages: 2, hasNext: true, hasPrev: false },
        });
      });
      return {};
    });
    openAt('/knowledge-base');

    await screen.findByRole('row', { name: 'Engineering' });
    await chooseRowAction('Engineering', 'Delete');
    const dialog = await screen.findByRole('dialog');
    typeInto(within(dialog).getByRole('textbox'), 'DELETE');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));

    await waitFor(() => expect(api.hub.getNavigationNodes).toHaveBeenCalledWith(expect.objectContaining({ page: 2 })));
    await waitFor(() => expect(sidebarIds()).toEqual([]));
    const state = useKnowledgeBaseStore.getState();
    expect(state.nodes.map((n) => n.id)).toEqual([]);
    expect(state.appNodes.map((n) => n.id)).toEqual([]);
  });

  it('says the collection was deleted, not that deleting failed, when only the list reload fails', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    withCollections([ENGINEERING]);
    openAt('/knowledge-base');
    await screen.findByRole('row', { name: 'Engineering' });
    api.kb.deleteNode.mockImplementation(async () => {
      api.hub.getNavigationNodes.mockRejectedValue(new Error('offline'));
      return {};
    });

    act(() =>
      useKnowledgeBaseStore.setState({
        pendingSidebarAction: { type: 'delete', nodeId: 'kb-eng', nodeName: 'Engineering', nodeType: 'app' },
      }),
    );
    const dialog = await screen.findByRole('dialog');
    typeInto(within(dialog).getByRole('textbox'), 'DELETE');
    fireEvent.click(within(dialog).getByRole('button', { name: /Delete/ }));

    await waitFor(() =>
      expect(toastTexts()).toContain(
        "Couldn't update the list — The collection was deleted, but the list didn't refresh. Refresh the page to see the latest list.",
      ),
    );
    expect(toastTexts()).toContain('"Engineering" deleted successfully');
    expect(toastTexts().some((t) => t.startsWith('Failed to delete'))).toBe(false);
  });

  it.each([
    {
      outcome: 'the list reload fails after the delete',
      setup: () => api.kb.deleteNode.mockImplementation(async () => {
        api.hub.getNavigationNodes.mockRejectedValue(new Error('offline'));
        return {};
      }),
      message: "Couldn't update the list — The file was deleted, but the list didn't refresh. Refresh the page to see the latest list.",
    },
    {
      outcome: 'the delete itself fails',
      setup: () => api.kb.deleteNode.mockRejectedValue(new Error('')),
      message: "Failed to delete file — That didn't work. Try again. If it keeps happening, contact your workspace admin.",
    },
    {
      outcome: 'our own guard refuses it before any request, naming the id',
      setup: () =>
        api.kb.deleteNode.mockRejectedValue(new Error('Cannot delete "rec-spec": node type record without its collection')),
      message: "Failed to delete file — That didn't work. Try again. If it keeps happening, contact your workspace admin.",
    },
  ])('calls a deleted record a file when $outcome', async ({ setup, message }) => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    await openEngineering();
    setup();

    act(() =>
      useKnowledgeBaseStore.setState({
        pendingSidebarAction: { type: 'delete', nodeId: 'rec-spec', nodeName: 'spec.pdf', nodeType: 'record', rootKbId: 'kb-eng' },
      }),
    );
    const dialog = await screen.findByRole('dialog');
    const confirmBox = within(dialog).queryByRole('textbox');
    if (confirmBox) typeInto(confirmBox, 'DELETE');
    fireEvent.click(within(dialog).getByRole('button', { name: /Delete/ }));

    await waitFor(() => expect(toastTexts()).toContain(message));
    expect(toastTexts().some((t) => t.includes('collection'))).toBe(false);
  });

  it("says why a delete was refused, in the server's words, and keeps the dialog open", async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    withCollections([ENGINEERING]);
    openAt('/knowledge-base');
    await screen.findByRole('row', { name: 'Engineering' });
    api.kb.deleteNode.mockRejectedValue(
      serverRefusal(403, nodeError('HTTP_FORBIDDEN', 'Only an owner can delete this collection', 'req-del-1')),
    );

    act(() =>
      useKnowledgeBaseStore.setState({
        pendingSidebarAction: { type: 'delete', nodeId: 'kb-eng', nodeName: 'Engineering', nodeType: 'app' },
      }),
    );
    const dialog = await screen.findByRole('dialog');
    typeInto(within(dialog).getByRole('textbox'), 'DELETE');
    fireEvent.click(within(dialog).getByRole('button', { name: /Delete/ }));

    await waitFor(() =>
      expect(toastTexts()).toContain(
        'Failed to delete collection — Only an owner can delete this collection. Reference: req-del-1',
      ),
    );
    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(toastTexts()).not.toContain('"Engineering" deleted successfully');
  });

  it('keeps an open folder open when "load more" brings in another collection', async () => {
    api.hub.getNavigationNodes.mockImplementation(async ({ page }: { page?: number }) =>
      (page ?? 1) === 1
        ? hubResponse([ENGINEERING], {
            pagination: { page: 1, limit: 20, totalItems: 21, totalPages: 2, hasNext: true, hasPrev: false },
          })
        : hubResponse([SALES], {
            pagination: { page: 2, limit: 20, totalItems: 21, totalPages: 2, hasNext: false, hasPrev: true },
          }),
    );
    openAt('/knowledge-base');
    await screen.findByRole('row', { name: 'Engineering' });
    await waitFor(() => expect(useKnowledgeBaseStore.getState().appRootListPagination).toEqual({ hasNext: true, nextCursor: 'p2' }));
    act(() => {
      const kb = useKnowledgeBaseStore.getState();
      kb.cacheNodeChildren('kb-eng', [DESIGNS]);
      kb.toggleFolderExpanded('kb-eng');
      kb.reMergeCachedChildrenIntoTree();
    });
    expect(engineeringChildIds()).toEqual(['folder-designs']);

    await act(async () => {
      await loadMoreRootAppList();
    });

    expect(sidebarIds().sort()).toEqual(['kb-eng', 'kb-sales']);
    expect(engineeringChildIds()).toEqual(['folder-designs']);
  });

  it.each([
    { sharing: 'private', engineering: ENGINEERING },
    { sharing: 'shared', engineering: collection('kb-eng', 'Engineering', { sharingStatus: 'shared' }) },
  ])('keeps a folder open inside a folder when "load more" runs ($sharing collection)', async ({ engineering }) => {
    const MOCKUPS = hubNode({ id: 'folder-mockups', name: 'Mockups', nodeType: 'folder', parentId: 'folder-designs' });
    api.hub.getNavigationNodes.mockImplementation(async ({ page }: { page?: number }) =>
      (page ?? 1) === 1
        ? hubResponse([engineering], {
            pagination: { page: 1, limit: 20, totalItems: 21, totalPages: 2, hasNext: true, hasPrev: false },
          })
        : hubResponse([SALES], {
            pagination: { page: 2, limit: 20, totalItems: 21, totalPages: 2, hasNext: false, hasPrev: true },
          }),
    );
    openAt('/knowledge-base');
    await screen.findByRole('row', { name: 'Engineering' });
    await waitFor(() => expect(useKnowledgeBaseStore.getState().appRootListPagination).toEqual({ hasNext: true, nextCursor: 'p2' }));
    act(() => {
      const kb = useKnowledgeBaseStore.getState();
      kb.cacheNodeChildren('kb-eng', [DESIGNS]);
      kb.toggleFolderExpanded('kb-eng');
      kb.addNodes([DESIGNS]);
      kb.cacheNodeChildren('folder-designs', [MOCKUPS]);
      kb.toggleFolderExpanded('folder-designs');
      kb.addNodes([MOCKUPS]);
      const tree = useKnowledgeBaseStore.getState().categorizedNodes!;
      const section = engineering.sharingStatus === 'shared' ? 'shared' : 'private';
      const withDesigns = mergeChildrenIntoTree(tree[section], 'kb-eng', [DESIGNS]);
      kb.setCategorizedNodes({ ...tree, [section]: mergeChildrenIntoTree(withDesigns, 'folder-designs', [MOCKUPS]) });
    });
    expect(childIdsOf('folder-designs')).toEqual(['folder-mockups']);

    await act(async () => {
      await loadMoreRootAppList();
    });

    expect(sidebarIds().sort()).toEqual(['kb-eng', 'kb-sales']);
    expect(engineeringChildIds()).toEqual(['folder-designs']);
    expect(childIdsOf('folder-designs')).toEqual(['folder-mockups']);
    expect(useKnowledgeBaseStore.getState().nodes.map((n) => n.id)).toContain('folder-designs');
  });

  it('keeps a collection created while the first load of the list was still in flight', async () => {
    const heldFirstLoads: Array<(value: unknown) => void> = [];
    let created = false;
    const NEW_KB = collection('kb-new', 'Handbook');
    api.hub.getNavigationNodes.mockImplementation(() => {
      if (created) return Promise.resolve(hubResponse([NEW_KB, ENGINEERING]));
      return new Promise((resolve) => heldFirstLoads.push(resolve));
    });
    api.kb.createKnowledgeBase.mockImplementation(async () => {
      created = true;
      return { id: 'kb-new', name: 'Handbook' };
    });
    openAt('/knowledge-base');
    await waitFor(() => expect(heldFirstLoads.length).toBeGreaterThan(0));

    act(() => useKnowledgeBaseStore.setState({ pendingSidebarAction: { type: 'create-collection' } }));
    const dialog = await screen.findByRole('dialog');
    typeInto(within(dialog).getByPlaceholderText('e.g. Engineering'), 'Handbook');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create' }));
    await waitFor(() => expect(sidebarIds().sort()).toEqual(['kb-eng', 'kb-new']));

    await act(async () => {
      for (const resolve of heldFirstLoads) resolve(hubResponse([ENGINEERING]));
    });

    expect(sidebarIds().sort()).toEqual(['kb-eng', 'kb-new']);
    expect(useKnowledgeBaseStore.getState().appNodes.map((n) => n.id).sort()).toEqual(['kb-eng', 'kb-new']);
  });

  it('takes a deleted collection out of the sidebar without waiting for the list to reload', async () => {
    api.hub.getNavigationNodes.mockResolvedValue(hubResponse([ENGINEERING, SALES]));
    api.kb.deleteNode.mockImplementation(async () => {
      api.hub.getNavigationNodes.mockReturnValue(new Promise(() => {}));
      return {};
    });
    openAt('/knowledge-base');

    await screen.findByRole('row', { name: 'Engineering' });
    await chooseRowAction('Engineering', 'Delete');
    const dialog = await screen.findByRole('dialog');
    typeInto(within(dialog).getByRole('textbox'), 'DELETE');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));

    await waitFor(() => {
      const tree = useKnowledgeBaseStore.getState().categorizedNodes;
      expect([...(tree?.shared ?? []), ...(tree?.private ?? [])].map((n) => n.id)).toEqual(['kb-sales']);
    });
  });
});

describe('Knowledge base page — working with files', () => {
  it('opens a preview of a file when it is clicked', async () => {
    await openEngineering();
    api.kb.getRecordDetails.mockResolvedValue({ record: { recordName: 'spec.pdf', mimeType: 'application/pdf', sizeInBytes: 2048 } });
    api.kb.streamRecord.mockResolvedValue(new Blob(['%PDF'], { type: 'application/pdf' }));

    fireEvent.click(row('spec.pdf'));

    const preview = await screen.findByRole('region', { name: 'File preview' });
    expect(within(preview).getByText('spec.pdf')).toBeTruthy();
    expect(await within(preview).findByText('Showing blob:preview')).toBeTruthy();
    expect(api.kb.streamRecord).toHaveBeenCalledWith('rec-spec', undefined);

    fireEvent.click(within(preview).getByRole('button', { name: 'Close preview' }));
    // It slides out before it goes.
    await waitFor(() => expect(screen.queryByRole('region', { name: 'File preview' })).toBeNull());
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:preview');
  });

  it('opens a chat scoped to the file being previewed', async () => {
    await openEngineering();
    api.kb.getRecordDetails.mockResolvedValue({ record: { recordName: 'spec.pdf', mimeType: 'application/pdf', sizeInBytes: 2048 } });
    api.kb.streamRecord.mockResolvedValue(new Blob(['%PDF'], { type: 'application/pdf' }));

    fireEvent.click(row('spec.pdf'));

    const preview = await screen.findByRole('region', { name: 'File preview' });
    fireEvent.click(within(preview).getByRole('button', { name: 'Chat' }));

    expect(router.push).toHaveBeenCalledWith('/chat');
    expect(usePendingChatStore.getState().pending).toMatchObject({
      message: '',
      pageContext: {
        selectedNodes: [{ id: 'rec-spec', name: 'spec.pdf', nodeType: 'record' }],
      },
    });
  });

  it('does not download a file the viewer cannot render', async () => {
    await openEngineering();
    api.kb.getRecordDetails.mockResolvedValue({ record: { recordName: 'spec.pdf', previewRenderable: false } });

    fireEvent.click(row('spec.pdf'));

    const preview = await screen.findByRole('region', { name: 'File preview' });
    await waitFor(() => expect(within(preview).queryByText('Loading preview')).toBeNull());
    expect(api.kb.streamRecord).not.toHaveBeenCalled();
  });

  it('explains in plain words when a preview cannot be opened', async () => {
    await openEngineering();
    api.kb.getRecordDetails.mockRejectedValue(new Error('Request failed with status code 500'));

    fireEvent.click(row('spec.pdf'));

    expect(await screen.findByRole('alert')).toHaveProperty(
      'textContent',
      "We couldn't open a preview of this file. Try downloading it instead, or try again in a moment.",
    );
  });

  describe('a PDF too large to download before showing', () => {
    const LARGE = { record: { recordName: 'spec.pdf', mimeType: 'application/pdf', sizeInBytes: 534 * 1024 * 1024 } };
    const SMALL_TEXT = { record: { recordName: 'notes.txt', mimeType: 'text/plain', sizeInBytes: 10 } };
    const pdf = () => new Blob(['%PDF'], { type: 'application/pdf' });
    const preview = () => screen.findByRole('region', { name: 'File preview' });
    function hold() {
      let resolve!: () => void;
      ranges.gate = new Promise<void>((r) => {
        resolve = r;
      });
      return () => act(async () => resolve());
    }

    it('opens by byte ranges, without downloading the whole file, and stops reading them when closed', async () => {
      await openEngineering();
      api.kb.getRecordDetails.mockResolvedValue(LARGE);
      api.kb.streamRecord.mockResolvedValue(pdf());

      fireEvent.click(row('spec.pdf'));

      const panel = await preview();
      expect(await within(panel).findByText('Showing pages by range')).toBeTruthy();
      expect(ranges.opened.map((o) => o.recordId)).toEqual(['rec-spec']);
      expect(api.kb.streamRecord).not.toHaveBeenCalled();

      fireEvent.click(within(panel).getByRole('button', { name: 'Close preview' }));
      expect(ranges.opened[0].source.destroy).toHaveBeenCalledTimes(1);
    });

    it('opens a small PDF whole, with no range request', async () => {
      await openEngineering();
      api.kb.getRecordDetails.mockResolvedValue({ record: { ...LARGE.record, sizeInBytes: 2048 } });
      api.kb.streamRecord.mockResolvedValue(pdf());

      fireEvent.click(row('spec.pdf'));

      expect(await within(await preview()).findByText('Showing blob:preview')).toBeTruthy();
      expect(ranges.opened).toEqual([]);
      expect(api.kb.streamRecord).toHaveBeenCalledWith('rec-spec', undefined);
    });

    it('opens the whole file when the server does not answer a range', async () => {
      ranges.answer = 'whole';
      await openEngineering();
      api.kb.getRecordDetails.mockResolvedValue(LARGE);
      api.kb.streamRecord.mockResolvedValue(pdf());

      fireEvent.click(row('spec.pdf'));

      const panel = await preview();
      expect(await within(panel).findByText('Showing blob:preview')).toBeTruthy();
      expect(within(panel).queryByText('Showing pages by range')).toBeNull();
      expect(ranges.opened).toHaveLength(1);
      expect(api.kb.streamRecord).toHaveBeenCalledTimes(1);
    });

    it('reuses a whole copy already held instead of reading ranges', async () => {
      ranges.held.add('rec-spec');
      await openEngineering();
      api.kb.getRecordDetails.mockResolvedValue(LARGE);
      api.kb.streamRecord.mockResolvedValue(pdf());

      fireEvent.click(row('spec.pdf'));

      expect(await within(await preview()).findByText('Showing blob:preview')).toBeTruthy();
      expect(ranges.opened).toEqual([]);
    });

    it('opens the whole file in place when range mode ends mid-document', async () => {
      await openEngineering();
      api.kb.getRecordDetails.mockResolvedValue(LARGE);
      api.kb.streamRecord.mockResolvedValue(pdf());
      fireEvent.click(row('spec.pdf'));
      const panel = await preview();
      await within(panel).findByText('Showing pages by range');

      act(() => ranges.opened[0].onFallback?.('whole-body'));

      expect(await within(await preview()).findByText('Showing blob:preview')).toBeTruthy();
      expect(ranges.opened[0].source.destroy).toHaveBeenCalledTimes(1);
      // The whole file is not read by ranges again.
      expect(ranges.opened).toHaveLength(1);
      expect(api.kb.streamRecord).toHaveBeenCalledTimes(1);
    });

    it('drops a range open that lands after the preview was closed', async () => {
      const release = hold();
      await openEngineering();
      api.kb.getRecordDetails.mockResolvedValue(LARGE);
      fireEvent.click(row('spec.pdf'));
      const panel = await preview();
      await waitFor(() => expect(ranges.opened).toHaveLength(1));

      fireEvent.click(within(panel).getByRole('button', { name: 'Close preview' }));
      await waitFor(() => expect(screen.queryByRole('region', { name: 'File preview' })).toBeNull());
      await release();

      expect(ranges.opened[0].source.destroy).toHaveBeenCalledTimes(1);
      expect(screen.queryByRole('region', { name: 'File preview' })).toBeNull();
      expect(api.kb.streamRecord).not.toHaveBeenCalled();
    });

    it('drops a range open that lands after another file was opened', async () => {
      const release = hold();
      await openEngineering();
      api.kb.getRecordDetails.mockImplementation(async (id: string) => (id === 'rec-spec' ? LARGE : SMALL_TEXT));
      api.kb.streamRecord.mockResolvedValue(new Blob(['hello'], { type: 'text/plain' }));
      fireEvent.click(row('spec.pdf'));
      await preview();
      await waitFor(() => expect(ranges.opened).toHaveLength(1));

      fireEvent.click(row('notes.txt'));
      const panel = await preview();
      expect(await within(panel).findByText('Showing blob:preview')).toBeTruthy();
      await release();

      expect(ranges.opened[0].source.destroy).toHaveBeenCalledTimes(1);
      expect(within(await preview()).getByRole('heading', { name: 'notes.txt' })).toBeTruthy();
      expect(screen.queryByText('Showing pages by range')).toBeNull();
    });

    it('stops reading ranges when the page is left', async () => {
      await openEngineering();
      api.kb.getRecordDetails.mockResolvedValue(LARGE);
      fireEvent.click(row('spec.pdf'));
      await within(await preview()).findByText('Showing pages by range');

      cleanup();

      expect(ranges.opened[0].source.destroy).toHaveBeenCalledTimes(1);
    });

    it("a folder's Details keeps the file shown open by ranges", async () => {
      await openEngineering();
      api.kb.getRecordDetails.mockResolvedValue(LARGE);
      fireEvent.click(row('spec.pdf'));
      await within(await preview()).findByText('Showing pages by range');

      await chooseRowAction('Designs', 'Details');

      expect(ranges.opened[0].source.destroy).not.toHaveBeenCalled();
      // The details panel is modal, so the preview behind it is hidden from the accessibility tree, not unmounted.
      expect(screen.getByText('Showing pages by range')).toBeTruthy();
    });
  });

  it('downloads a file from its menu', async () => {
    await openEngineering();
    api.kb.streamDownloadRecord.mockResolvedValue(undefined);

    await chooseRowAction('spec.pdf', 'Download');

    await waitFor(() => expect(api.kb.streamDownloadRecord).toHaveBeenCalledWith('rec-spec', 'spec.pdf'));
  });

  it('retries indexing a file that failed to index', async () => {
    await openEngineering();
    api.kb.reindexItem.mockResolvedValue({});

    await chooseRowAction('notes.txt', 'Retry indexing');

    await waitFor(() => expect(api.kb.reindexItem).toHaveBeenCalledWith('rec-notes', 0, undefined));
    await waitFor(() => expect(useToastStore.getState().toasts.some((t) => t.variant === 'success')).toBe(true));
  });

  it('asks before force-reindexing a file that already indexed', async () => {
    await openEngineering();
    api.kb.reindexItem.mockResolvedValue({});

    await chooseRowAction('spec.pdf', 'Force reindex');
    const dialog = await screen.findByRole('alertdialog');
    expect(within(dialog).getByText('Start force reindex?')).toBeTruthy();
    expect(api.kb.reindexItem).not.toHaveBeenCalled();

    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm' }));
    // A Force reindex says so: the server re-parses and re-indexes, and bypasses every stored result.
    await waitFor(() => expect(api.kb.reindexItem).toHaveBeenCalledWith('rec-spec', 0, undefined, true));
  });

  it('a retry of a failed file is not a force reindex', async () => {
    await openEngineering();
    api.kb.reindexItem.mockResolvedValue({});

    await chooseRowAction('notes.txt', 'Retry indexing');

    await waitFor(() => expect(api.kb.reindexItem).toHaveBeenCalled());
    expect(api.kb.reindexItem.mock.calls[0]).toEqual(['rec-notes', 0, undefined]);
  });

  it('keeps the success when only the list refresh after a reindex fails, and offers no retry that would resend it', async () => {
    await openEngineering();
    api.kb.reindexItem.mockImplementation(async () => {
      // The request is accepted; the refresh of the page that follows it then fails.
      for (const [name, fn] of Object.entries(api.kb)) {
        if (name !== 'reindexItem' && vi.isMockFunction(fn)) fn.mockRejectedValue(new Error('refresh failed'));
      }
      return {};
    });

    await chooseRowAction('notes.txt', 'Retry indexing');

    await waitFor(() => expect(useToastStore.getState().toasts.some((t) => t.variant === 'success')).toBe(true));
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 100)); });
    expect(useToastStore.getState().toasts.some((t) => t.variant === 'error')).toBe(false);
    expect(api.kb.reindexItem).toHaveBeenCalledTimes(1);
  });

  it('offers to try again when reindexing could not start', async () => {
    await openEngineering();
    api.kb.reindexItem.mockRejectedValueOnce(new Error('Error publishing to Kafka topic records')).mockResolvedValue({});

    await chooseRowAction('notes.txt', 'Retry indexing');

    await waitFor(() =>
      expect(toastTexts()).toContain("We couldn't start reindexing. Please try again in a moment."),
    );
    const failed = useToastStore.getState().toasts.find((t) => t.variant === 'error');
    act(() => failed?.action?.onClick());
    await waitFor(() => expect(api.kb.reindexItem).toHaveBeenCalledTimes(2));
  });

  it('reindexes everything inside a folder', async () => {
    await openEngineering();
    api.kb.reindexItem.mockResolvedValue({});

    await chooseRowAction('Designs', 'Index all');

    await waitFor(() => expect(api.kb.reindexItem).toHaveBeenCalledWith('folder-designs', 100, undefined));
  });

  it('moves a file to another folder', async () => {
    await openEngineering();
    api.kb.moveItem.mockResolvedValue({});

    await chooseRowAction('spec.pdf', 'Move');
    fireEvent.click(await screen.findByRole('button', { name: 'Move into Archive' }));

    await waitFor(() => expect(api.kb.moveItem).toHaveBeenCalledWith('kb-eng', 'rec-spec', 'folder-archive'));
    await waitFor(() => expect(toastTexts()).toContain('Item moved successfully — "spec.pdf" has been moved'));
  });

  it('takes a moved file out of the list while the server still names it there, and asks again', async () => {
    await openEngineering();
    api.kb.moveItem.mockResolvedValue({});
    const before = api.hub.loadFolderData.mock.calls.length;

    await chooseRowAction('spec.pdf', 'Move');
    fireEvent.click(await screen.findByRole('button', { name: 'Move into Archive' }));

    await waitFor(() => expect(api.hub.loadFolderData.mock.calls.length).toBe(before + 1));
    await waitFor(() => expect(queryRow('spec.pdf')).toBeNull());
    expect(queryRow('notes.txt')).toBeTruthy();
    await waitFor(() => expect(api.hub.loadFolderData.mock.calls.length).toBe(before + 2), { timeout: 4000 });
    expect(queryRow('spec.pdf')).toBeNull();
  });

  it('replaces a file with a new version', async () => {
    await openEngineering();
    api.kb.replaceRecord.mockResolvedValue({});

    await chooseRowAction('spec.pdf', 'Replace');
    fireEvent.click(await screen.findByRole('button', { name: 'Replace with spec-v2.pdf' }));

    await waitFor(() =>
      expect(api.kb.replaceRecord).toHaveBeenCalledWith('rec-spec', expect.any(File), 'spec.pdf', expect.any(Function)),
    );
    await waitFor(() =>
      expect(toastTexts()).toContain('File replaced successfully — "spec.pdf" has been replaced with "spec-v2.pdf"'),
    );
  });

  it('switches between list and grid layouts', async () => {
    await openEngineering();

    fireEvent.click(screen.getAllByRole('radio')[0]);

    expect(await screen.findByRole('gridcell', { name: 'spec.pdf' })).toBeTruthy();
    expect(queryRow('spec.pdf')).toBeNull();
  });

  it('sorts a collection by file name from the column header, ascending then descending', async () => {
    await openEngineering();
    const lastSort = () => {
      const [, , params] = api.hub.loadFolderData.mock.calls.at(-1)!;
      return { sortBy: params.sortBy, sortOrder: params.sortOrder };
    };

    fireEvent.click(screen.getByRole('button', { name: 'File name' }));
    await waitFor(() => expect(lastSort()).toEqual({ sortBy: 'name', sortOrder: 'asc' }));
    expect(useKnowledgeBaseStore.getState().sort).toEqual({ field: 'name', order: 'asc' });

    fireEvent.click(screen.getByRole('button', { name: 'File name' }));
    await waitFor(() => expect(lastSort()).toEqual({ sortBy: 'name', sortOrder: 'desc' }));
  });

  it.each([
    ['the type sort', 'type'],
    ['the older name of the type sort', 'nodeType'],
  ])('opens a collection link with %s and asks the API for its type sort', async (_what, field) => {
    withCollections();
    api.hub.loadFolderData.mockResolvedValue(engineeringContents());
    openAt(`/knowledge-base?nodeType=app&nodeId=kb-eng&sortField=${field}&sortOrder=asc`);
    await screen.findByRole('row', { name: 'spec.pdf' });

    const [, , params] = api.hub.loadFolderData.mock.calls.at(-1)!;
    expect({ sortBy: params.sortBy, sortOrder: params.sortOrder }).toEqual({ sortBy: 'type', sortOrder: 'asc' });
  });

  it('loads the next page of a large collection', async () => {
    withCollections();
    api.hub.loadFolderData.mockImplementation(pagedByCursor(async (_type: string, _id: string, params: { page: number }) => {
      const page = engineeringContents(params.page === 1 ? [DESIGNS, SPEC] : [NOTES]);
      page.pagination = {
        page: params.page,
        limit: 50,
        totalItems: 120,
        totalPages: 3,
        startIndex: (params.page - 1) * 50 + 1,
        endIndex: params.page * 50,
        hasNext: params.page < 3,
        hasPrev: params.page > 1,
      };
      return page;
    }, 2));
    openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
    await screen.findByRole('row', { name: 'spec.pdf' });
    expect(screen.getByText('Showing 1-50 of 120')).toBeTruthy();

    fireEvent.click(screen.getByText('Next'));

    expect(await screen.findByRole('row', { name: 'notes.txt' })).toBeTruthy();
    expect(screen.getByText('Showing 51-100 of 120')).toBeTruthy();
    expect(currentUrl()).toContain(`cursor=${pageCursor(2)}`);
    expect(api.hub.loadFolderData).toHaveBeenLastCalledWith(
      'app', 'kb-eng', expect.objectContaining({ cursor: pageCursor(2) }), expect.anything(),
    );
  });
});

describe('Knowledge base page — extension slots', () => {
  it('hands the ticked rows and the list refresh to the selection bar', async () => {
    await openEngineering();
    fireEvent.click(within(row('spec.pdf')).getByRole('checkbox'));
    await waitFor(() => expect(slots.selection.props).not.toBeNull());

    expect(slots.selection.props?.selectedItems.map((i) => i.id)).toEqual(['rec-spec']);
    api.hub.loadFolderData.mockClear();
    await act(async () => slots.selection.props?.onChanged?.());
    await waitFor(() => expect(api.hub.loadFolderData).toHaveBeenCalled());
  });

  it('asks the upload hook about the open collection and calls its callbacks around an upload', async () => {
    await openEngineering();
    expect(slots.hookArgs).toContain('kb-eng');
    const order: string[] = [];
    slots.extras.onUploadStart = () => order.push('start');
    slots.extras.onFileSucceeded = (id) => order.push(`ok:${id}`);
    slots.extras.onUploadEnd = () => order.push('end');
    const file = new File(['x'], 'readme.txt', { type: 'text/plain' });
    upload.items = [{ id: 'u1', name: file.name, size: 1, type: 'file', file }];
    api.kb.streamUpload.mockImplementation(
      async (_kb: string, _folder: string | null, _files: File[], _meta: unknown, opts: { onEvent: (e: { event: string; data?: unknown }) => void }) => {
        opts.onEvent({ event: 'file:succeeded', data: { filePath: 'readme.txt', recordId: 'rec-new' } });
        opts.onEvent({ event: 'done' });
      },
    );

    await chooseFromNewMenu('Upload data');
    fireEvent.click(await screen.findByRole('button', { name: 'Upload chosen files' }));

    await waitFor(() => expect(order).toEqual(['start', 'ok:rec-new', 'end']));
  });

  it('calls the end callback when every picked file is over the size limit and nothing is sent', async () => {
    await openEngineering();
    const order: string[] = [];
    slots.extras.onUploadStart = () => order.push('start');
    slots.extras.onUploadEnd = () => order.push('end');
    const huge = new File(['x'], 'dump.bin', { type: 'application/octet-stream' });
    Object.defineProperty(huge, 'size', { value: 50 * 1024 * 1024 });
    upload.items = [{ id: 'u1', name: huge.name, size: huge.size, type: 'file', file: huge }];

    await chooseFromNewMenu('Upload data');
    fireEvent.click(await screen.findByRole('button', { name: 'Upload chosen files' }));

    await waitFor(() => expect(order).toEqual(['start', 'end']));
    expect(api.kb.streamUpload).not.toHaveBeenCalled();
  });

  it('calls the end callback when there are no files to upload', async () => {
    await openEngineering();
    const order: string[] = [];
    slots.extras.onUploadStart = () => order.push('start');
    slots.extras.onUploadEnd = () => order.push('end');
    upload.items = [];

    await chooseFromNewMenu('Upload data');
    fireEvent.click(await screen.findByRole('button', { name: 'Upload chosen files' }));

    await waitFor(() => expect(order).toEqual(['start', 'end']));
  });

  it('uploads normally when the hook provides no callbacks', async () => {
    await openEngineering();
    const file = new File(['x'], 'readme.txt', { type: 'text/plain' });
    upload.items = [{ id: 'u1', name: file.name, size: 1, type: 'file', file }];
    api.kb.streamUpload.mockImplementation(
      async (_kb: string, _folder: string | null, _files: File[], _meta: unknown, opts: { onEvent: (e: { event: string; data?: unknown }) => void }) => {
        opts.onEvent({ event: 'file:succeeded', data: { filePath: 'readme.txt' } });
        opts.onEvent({ event: 'done' });
      },
    );
    await chooseFromNewMenu('Upload data');
    fireEvent.click(await screen.findByRole('button', { name: 'Upload chosen files' }));
    await waitFor(() => expect(api.kb.streamUpload).toHaveBeenCalledTimes(1));
  });
});

describe('Knowledge base page — selecting several items', () => {
  async function selectSpecAndNotes() {
    await openEngineering();
    fireEvent.click(within(row('spec.pdf')).getByRole('checkbox'));
    fireEvent.click(within(row('notes.txt')).getByRole('checkbox'));
    expect(await screen.findByText('2 selected')).toBeTruthy();
  }

  it('deletes the selected files after confirmation', async () => {
    await selectSpecAndNotes();
    api.kb.bulkDelete.mockResolvedValue([
      { status: 'fulfilled', value: {} },
      { status: 'fulfilled', value: {} },
    ]);

    const bar = screen.getByText('2 selected').parentElement!;
    fireEvent.click(within(bar).getByRole('button', { name: /Delete/ }));
    const dialog = await screen.findByRole('dialog');
    typeInto(within(dialog).getByRole('textbox'), 'DELETE');
    fireEvent.click(within(dialog).getByRole('button', { name: /Delete/ }));

    await waitFor(() =>
      expect(api.kb.bulkDelete).toHaveBeenCalledWith([
        { id: 'rec-spec', name: 'spec.pdf', nodeType: 'record', kbId: 'kb-eng' },
        { id: 'rec-notes', name: 'notes.txt', nodeType: 'record', kbId: 'kb-eng' },
      ]),
    );
    await waitFor(() => expect(toastTexts()).toContain('Successfully deleted 2 items'));
  });

  it('reindexes the selected files together', async () => {
    await selectSpecAndNotes();
    api.kb.bulkReindex.mockResolvedValue([
      { status: 'fulfilled', value: {} },
      { status: 'rejected', reason: new Error('x') },
    ]);

    const bar = screen.getByText('2 selected').parentElement!;
    fireEvent.click(within(bar).getByRole('button', { name: /Reindex/ }));

    await waitFor(() => expect(toastTexts()).toContain('Reindexed 1 items, 1 failed'));
  });

  it('opens a new chat scoped to the selected files, without sending anything', async () => {
    await selectSpecAndNotes();

    const bar = screen.getByText('2 selected').parentElement!;
    fireEvent.click(within(bar).getByRole('button', { name: /Chat/ }));

    expect(router.push).toHaveBeenCalledWith('/chat');
    expect(usePendingChatStore.getState().pending).toMatchObject({
      message: '',
      pageContext: {
        selectedNodes: [
          { id: 'rec-spec', name: 'spec.pdf', nodeType: 'record' },
          { id: 'rec-notes', name: 'notes.txt', nodeType: 'record' },
        ],
      },
    });
  });

  it('takes a selected folder to the chat as a folder', async () => {
    await openEngineering();
    fireEvent.click(within(row('Designs')).getByRole('checkbox'));
    const bar = (await screen.findByText('1 selected')).parentElement!;

    fireEvent.click(within(bar).getByRole('button', { name: /Chat/ }));

    expect(usePendingChatStore.getState().pending?.pageContext.selectedNodes).toMatchObject([
      { id: DESIGNS.id, name: 'Designs', nodeType: 'folder' },
    ]);
  });

  it('takes to the chat exactly the files the bar counts, after moving to another page', async () => {
    withCollections();
    api.hub.loadFolderData.mockImplementation(pagedByCursor(async (_type: string, _id: string, params: { page: number }) => {
      const page = engineeringContents(params.page === 1 ? [SPEC] : [NOTES]);
      page.pagination = {
        page: params.page,
        limit: 50,
        totalItems: 100,
        totalPages: 2,
        startIndex: (params.page - 1) * 50 + 1,
        endIndex: params.page * 50,
        hasNext: params.page < 2,
        hasPrev: params.page > 1,
      };
      return page;
    }, 2));
    openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
    fireEvent.click(within(await screen.findByRole('row', { name: 'spec.pdf' })).getByRole('checkbox'));
    fireEvent.click(screen.getByText('Next'));
    fireEvent.click(within(await screen.findByRole('row', { name: 'notes.txt' })).getByRole('checkbox'));
    // A collection's listing starts each page with nothing ticked.
    const bar = (await screen.findByText('1 selected')).parentElement!;

    fireEvent.click(within(bar).getByRole('button', { name: /Chat/ }));

    expect(usePendingChatStore.getState().pending?.pageContext.selectedNodes?.map((node) => node.name)).toEqual([
      'notes.txt',
    ]);
  });

  it('clears the selection', async () => {
    await selectSpecAndNotes();

    const bar = screen.getByText('2 selected').parentElement!;
    fireEvent.click(within(bar).getByRole('button', { name: 'Clear selection' }));

    await waitFor(() => expect(screen.queryByText('2 selected')).toBeNull());
  });
});

describe('Knowledge base page — uploading', () => {
  function fileOfSize(name: string, bytes: number) {
    const file = new File(['x'], name, { type: 'text/plain' });
    Object.defineProperty(file, 'size', { value: bytes });
    return file;
  }

  it('uploads files into the open collection and rejects one over the size limit without sending it', async () => {
    await openEngineering();
    const small = fileOfSize('readme.txt', 10);
    const huge = fileOfSize('dump.bin', 50 * 1024 * 1024);
    upload.items = [
      { id: 'u1', name: small.name, size: small.size, type: 'file', file: small },
      { id: 'u2', name: huge.name, size: huge.size, type: 'file', file: huge },
    ];
    api.kb.streamUpload.mockImplementation(
      async (_kb: string, _folder: string | null, _files: File[], _meta: unknown, opts: { onEvent: (e: { event: string; data?: unknown }) => void }) => {
        opts.onEvent({ event: 'file:succeeded', data: { filePath: 'readme.txt' } });
        opts.onEvent({ event: 'done' });
      },
    );
    api.hub.loadFolderData.mockClear();

    await chooseFromNewMenu('Upload data');
    fireEvent.click(await screen.findByRole('button', { name: 'Upload chosen files' }));

    await waitFor(() => expect(api.kb.streamUpload).toHaveBeenCalledTimes(1));
    const [kbId, folderId, files] = api.kb.streamUpload.mock.calls[0];
    expect([kbId, folderId, (files as File[]).map((f) => f.name)]).toEqual(['kb-eng', null, ['readme.txt']]);

    await waitFor(() => {
      const byName = Object.fromEntries(useUploadStore.getState().items.map((i) => [i.name, i]));
      expect(byName['readme.txt'].status).toBe('completed');
      expect(byName['dump.bin'].status).toBe('failed');
      expect(byName['dump.bin'].errors?.[0]).toContain('larger than the 5 MB limit');
    });
    await waitFor(() => expect(api.hub.loadFolderData).toHaveBeenCalled());
  });

  it('sends the other files when a picture needs an AI model that is not connected', async () => {
    await openEngineering();
    const [sheet, photo] = [fileOfSize('costs.xlsx', 10), fileOfSize('photo.png', 10)];
    upload.items = [sheet, photo].map((file) => ({ id: file.name, name: file.name, size: file.size, type: 'file' as const, file }));
    vi.mocked(refusedPictures).mockImplementationOnce(async (entries) => entries.filter((e) => e.file === photo));
    api.kb.streamUpload.mockImplementation(
      async (_kb: string, _folder: string | null, _files: File[], _meta: unknown, opts: { onEvent: (e: { event: string; data?: unknown }) => void }) => {
        opts.onEvent({ event: 'file:succeeded', data: { filePath: 'costs.xlsx' } });
        opts.onEvent({ event: 'done' });
      },
    );
    await chooseFromNewMenu('Upload data');
    fireEvent.click(await screen.findByRole('button', { name: 'Upload chosen files' }));

    await waitFor(() => {
      const byName = Object.fromEntries(useUploadStore.getState().items.map((i) => [i.name, i]));
      expect(byName['costs.xlsx'].status).toBe('completed');
      expect(byName['photo.png'].status).toBe('failed');
      expect(byName['photo.png'].errors?.[0]).toContain('need an AI model');
    });
    expect(api.kb.streamUpload).toHaveBeenCalledTimes(1);
    expect((api.kb.streamUpload.mock.calls[0][2] as File[]).map((f) => f.name)).toEqual(['costs.xlsx']);
  });

  it('sends nothing when the person signs out while a picture is being asked about', async () => {
    await openEngineering();
    const photo = fileOfSize('photo.png', 10);
    upload.items = [{ id: 'u1', name: photo.name, size: photo.size, type: 'file', file: photo }];
    vi.mocked(refusedPictures).mockImplementationOnce(async () => {
      clearSessionCache();
      return [];
    });
    await chooseFromNewMenu('Upload data');
    fireEvent.click(await screen.findByRole('button', { name: 'Upload chosen files' }));
    await waitFor(() => expect(refusedPictures).toHaveBeenCalled());
    await act(async () => {});
    expect(api.kb.streamUpload).not.toHaveBeenCalled();
  });

  it('does not offer Upload data on the collections list, where there is no collection to upload into', async () => {
    withCollections();
    openAt('/knowledge-base');
    await screen.findByRole('row', { name: 'Engineering' });

    const trigger = screen.getByTestId('new-dropdown-trigger');
    await act(async () => {
      fireEvent.keyDown(trigger, { key: 'Enter' });
    });
    expect(await screen.findByRole('menuitem', { name: /New folder$/ })).toBeTruthy();
    expect(screen.queryByRole('menuitem', { name: /Upload data$/ })).toBeNull();
  });

  it('opens the upload panel for files dropped on the list', async () => {
    await openEngineering();
    const file = fileOfSize('readme.txt', 10);
    const dataTransfer = { types: ['Files'], items: [{ getAsFile: () => file }], files: [file] };

    // false: the page took the drop, so the browser does not open the file.
    expect(fireEvent.drop(row('spec.pdf'), { dataTransfer })).toBe(false);

    expect(await screen.findByRole('button', { name: 'Upload chosen files' })).toBeTruthy();
  });

  it('only keeps the browser from opening a dropped file where the person may not upload', async () => {
    permissions.denied.add('editCollection');
    await openEngineering();
    const file = fileOfSize('readme.txt', 10);
    const dataTransfer = { types: ['Files'], items: [{ getAsFile: () => file }], files: [file] };

    expect(fireEvent.drop(row('spec.pdf'), { dataTransfer })).toBe(false);

    await act(async () => {});
    expect(screen.queryByRole('button', { name: 'Upload chosen files' })).toBeNull();
  });

  it('lists the files again once the network is back', async () => {
    await openEngineering();
    api.hub.loadFolderData.mockClear();

    fireEvent(window, new Event('online'));

    await waitFor(() => expect(api.hub.loadFolderData).toHaveBeenCalled());
  });

  it('marks every file failed when the upload connection drops', async () => {
    await openEngineering();
    const a = fileOfSize('a.txt', 10);
    upload.items = [{ id: 'u1', name: a.name, size: a.size, type: 'file', file: a }];
    api.kb.streamUpload.mockImplementation(
      async (_kb: string, _folder: string | null, _files: File[], _meta: unknown, opts: { onError: (e: Error) => void }) => {
        opts.onError(new Error('The upload was interrupted. Check your connection and upload again.'));
      },
    );

    await chooseFromNewMenu('Upload data');
    fireEvent.click(await screen.findByRole('button', { name: 'Upload chosen files' }));

    await waitFor(() => {
      const item = useUploadStore.getState().items.find((i) => i.name === 'a.txt');
      expect(item?.status).toBe('failed');
      expect(item?.errors).toContain('The upload was interrupted. Check your connection and upload again.');
    });
  });

  it("fails the batch with the reason in a relayed `{ error: { message } }` frame", async () => {
    await openEngineering();
    const a = fileOfSize('a.txt', 10);
    upload.items = [{ id: 'u1', name: a.name, size: a.size, type: 'file', file: a }];
    api.kb.streamUpload.mockImplementation(
      async (_kb: string, _folder: string | null, _files: File[], _meta: unknown, opts: { onEvent: (e: unknown) => void }) => {
        opts.onEvent({ event: 'error', data: { error: { code: 'QUOTA', message: 'Storage quota reached for this collection' } } });
      },
    );

    await chooseFromNewMenu('Upload data');
    fireEvent.click(await screen.findByRole('button', { name: 'Upload chosen files' }));

    await waitFor(() => {
      const item = useUploadStore.getState().items.find((i) => i.name === 'a.txt');
      expect(item?.status).toBe('failed');
      expect(item?.errors).toContain('Storage quota reached for this collection');
    });
  });

  it('uploads a folder so its files keep their paths, and fails files whose folder could not be created', async () => {
    await openEngineering();
    const files = ['one.txt', 'two.txt'].map((n) => fileOfSize(n, 10));
    upload.items = [
      {
        id: 'u1',
        name: 'Reports',
        size: 20,
        type: 'folder',
        filesWithPaths: files.map((file) => ({ file, relativePath: `q1/${file.name}` })),
      },
    ];
    api.kb.streamUpload.mockRejectedValue(new Error('Folder could not be created. Try again.'));

    await chooseFromNewMenu('Upload data');
    fireEvent.click(await screen.findByRole('button', { name: 'Upload chosen files' }));

    await waitFor(() => expect(api.kb.streamUpload).toHaveBeenCalled());
    const meta = api.kb.streamUpload.mock.calls[0][3] as { file_path: string }[];
    expect(meta.map((m) => m.file_path)).toEqual(['Reports/q1/one.txt', 'Reports/q1/two.txt']);
    await waitFor(() => {
      const failed = useUploadStore.getState().items.filter((i) => i.status === 'failed');
      expect(failed.map((i) => i.name).sort()).toEqual(['one.txt', 'two.txt']);
    });
  });

  it('stops at sign-out: the batch in flight is cancelled and no further batch is sent', async () => {
    await openEngineering();
    const folder = (name: string) => {
      const file = fileOfSize(`${name}.txt`, 10);
      return { id: name, name, size: 10, type: 'folder' as const, filesWithPaths: [{ file, relativePath: file.name }] };
    };
    // Two top-level folders: two batches, sent one after the other.
    upload.items = [folder('Reports'), folder('Slides')];
    const signals: AbortSignal[] = [];
    api.kb.streamUpload.mockImplementation(
      (_kb: string, _folder: string | null, _files: File[], _meta: unknown, opts: { signal: AbortSignal }) => {
        signals.push(opts.signal);
        return new Promise<void>((_resolve, reject) => {
          opts.signal.addEventListener('abort', () => reject(new Error('aborted')));
        });
      },
    );

    await chooseFromNewMenu('Upload data');
    fireEvent.click(await screen.findByRole('button', { name: 'Upload chosen files' }));
    await waitFor(() => expect(api.kb.streamUpload).toHaveBeenCalledTimes(1));

    useToastStore.setState({ toasts: [] });
    act(() => clearSessionCache());
    // Installed on the reset store, before the cancelled upload's code resumes.
    const finalizeSession = vi.fn();
    useUploadStore.setState({ finalizeSession });

    await waitFor(() => expect(signals[0].aborted).toBe(true));
    // The second folder's batch would have been sent by now had the loop kept going.
    await act(async () => {
      for (let i = 0; i < 10; i += 1) await Promise.resolve();
    });
    expect(api.kb.streamUpload).toHaveBeenCalledTimes(1);
    expect(finalizeSession).not.toHaveBeenCalled();
    expect(useUploadStore.getState().items).toEqual([]);
    expect(useToastStore.getState().toasts.filter((t) => t.variant === 'error')).toEqual([]);
    useUploadStore.setState(useUploadStore.getInitialState(), true);
  });
});

describe('Knowledge base page — a collection past the first page of the list, opened by link', () => {
  const firstPage = hubResponse([SALES], {
    pagination: { page: 1, limit: 20, totalItems: 21, totalPages: 2, hasNext: true, hasPrev: false },
  });
  /** The list has only Sales loaded; asked for one collection by id, the server answers `row`. */
  function listWithout(row: KnowledgeHubNode | null) {
    api.hub.getNavigationNodes.mockImplementation(async ({ connectorIds }: { connectorIds?: string }) =>
      connectorIds ? hubResponse(row && connectorIds === row.id ? [row] : []) : firstPage,
    );
  }
  const lookups = () => api.hub.getNavigationNodes.mock.calls.filter(([params]) => params?.connectorIds);
  const inDesigns = () =>
    folderResponse(
      { id: 'folder-designs', name: 'Designs', nodeType: 'folder' },
      [...ENGINEERING_TRAIL, { id: 'folder-designs', name: 'Designs', nodeType: 'folder' }],
      [hubNode({ id: 'rec-logo', name: 'logo.png', parentId: 'folder-designs' })],
    );

  it('gives its owner sharing, upload, and the row actions, after one lookup', async () => {
    listWithout(ENGINEERING);
    api.hub.loadFolderData.mockResolvedValue(engineeringContents());
    openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');

    fireEvent.click(await screen.findByRole('button', { name: 'Share' }));
    expect(await screen.findByRole('complementary', { name: 'Share collection' })).toBeTruthy();
    expect(sidebarIds().sort()).toEqual(['kb-eng', 'kb-sales']);
    expect(lookups()).toEqual([
      [expect.objectContaining({ connectorIds: 'kb-eng', nodeTypes: 'app', origins: 'COLLECTION', flattened: false, limit: 1 })],
    ]);

    await chooseFromNewMenu('Upload data');
    expect(await screen.findByRole('button', { name: 'Upload chosen files' })).toBeTruthy();
    const menu = await openRowMenu('spec.pdf');
    for (const action of ['Rename', 'Move', 'Delete']) {
      expect(within(menu).getByRole('menuitem', { name: new RegExp(`${action}$`) })).toBeTruthy();
    }
  });

  it('uploads into the collection, not into the folder as if it were one', async () => {
    listWithout(ENGINEERING);
    api.hub.loadFolderData.mockResolvedValue(inDesigns());
    api.kb.streamUpload.mockResolvedValue(undefined);
    const file = new File(['x'], 'readme.txt', { type: 'text/plain' });
    upload.items = [{ id: 'u1', name: file.name, size: file.size, type: 'file', file }];
    openAt('/knowledge-base?nodeType=folder&nodeId=folder-designs');
    await screen.findByRole('row', { name: 'logo.png' });
    await waitFor(() => expect(sidebarIds()).toContain('kb-eng'));

    await chooseFromNewMenu('Upload data');
    fireEvent.click(await screen.findByRole('button', { name: 'Upload chosen files' }));

    await waitFor(() => expect(api.kb.streamUpload).toHaveBeenCalled());
    expect(api.kb.streamUpload.mock.calls[0].slice(0, 2)).toEqual(['kb-eng', 'folder-designs']);
  });

  it('offers no sharing when the server does not list it for this person, and asks once', async () => {
    listWithout(null);
    api.hub.loadFolderData.mockResolvedValue(engineeringContents());
    openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
    await screen.findByRole('row', { name: 'spec.pdf' });
    await waitFor(() => expect(lookups()).toHaveLength(1));
    await act(async () => {});

    expect(screen.queryByRole('button', { name: 'Share' })).toBeNull();
    expect(sidebarIds()).toEqual(['kb-sales']);
    expect(lookups()).toHaveLength(1);
  });

  it('offers a reader no sharing once it is listed: the server said they may not', async () => {
    listWithout(ENGINEERING);
    api.hub.loadFolderData.mockResolvedValue({
      ...engineeringContents(),
      permissions: { ...OWNER_PERMISSIONS, role: 'READER', canManagePermissions: false, canUpload: false, canEdit: false, canDelete: false },
    });
    openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
    await screen.findByRole('row', { name: 'spec.pdf' });
    await waitFor(() => expect(sidebarIds()).toContain('kb-eng'));

    expect(screen.queryByRole('button', { name: 'Share' })).toBeNull();
  });

  it('asks for nothing more when the open collection is loaded already', async () => {
    await openEngineering();
    await waitFor(() => expect(sidebarIds()).toContain('kb-eng'));

    expect(lookups()).toHaveLength(0);
  });
});

describe('Knowledge base sidebar — the collections list cannot be read', () => {
  it('says so with a way to retry, not that there are no collections, and the retry lists them', async () => {
    api.hub.getNavigationNodes.mockRejectedValue(new Error('socket hang up'));
    nav.current!.reset('/knowledge-base');
    const view = renderInTheme(
      <>
        <div data-testid="sidebar-slot">
          <KnowledgeBaseSidebarSlot />
        </div>
        <KnowledgeBasePage />
      </>,
    );
    const sidebar = within(within(view.container).getByTestId('sidebar-slot'));

    expect((await sidebar.findByRole('alert')).textContent).toBe(
      "We couldn't load your collections. Check your connection, then select Try again.",
    );
    expect(sidebar.queryByText('No private files or folders have been added yet')).toBeNull();

    // A second failure keeps saying it, with the keyboard still on the button.
    const retry = sidebar.getByRole('button', { name: /Try again/ });
    retry.focus();
    fireEvent.click(retry);
    await waitFor(() => expect(useKnowledgeBaseStore.getState().isLoadingFlatCollections).toBe(false));
    expect(sidebar.getByRole('alert')).toBeTruthy();
    expect(document.activeElement).toBe(sidebar.getByRole('button', { name: /Try again/ }));

    withCollections();
    fireEvent.click(sidebar.getByRole('button', { name: /Try again/ }));
    expect(await sidebar.findByText('Engineering')).toBeTruthy();
    expect(sidebar.queryByRole('alert')).toBeNull();
  });
});

describe('Knowledge base page — folders and sharing', () => {
  it('creates a sub-folder inside the open folder', async () => {
    withCollections();
    api.hub.loadFolderData.mockResolvedValue(
      folderResponse(
        { id: 'folder-designs', name: 'Designs', nodeType: 'folder' },
        [...ENGINEERING_TRAIL, { id: 'folder-designs', name: 'Designs', nodeType: 'folder' }],
        [hubNode({ id: 'rec-logo', name: 'logo.png', parentId: 'folder-designs' })],
      ),
    );
    api.kb.createFolder.mockResolvedValue({});
    openAt('/knowledge-base?nodeType=folder&nodeId=folder-designs');
    await screen.findByRole('row', { name: 'logo.png' });

    await chooseFromNewMenu('New folder');
    const dialog = await screen.findByRole('dialog');
    typeInto(within(dialog).getByPlaceholderText('e.g. Engineering'), 'Icons');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create' }));

    await waitFor(() => expect(api.kb.createFolder).toHaveBeenCalledWith('kb-eng', 'Icons', '', 'folder-designs'));
  });

  it('lets the owner of a collection open its sharing panel', async () => {
    await openEngineering();
    useKnowledgeBaseStore.getState().setNodes([ENGINEERING]);

    fireEvent.click(await screen.findByRole('button', { name: 'Share' }));

    expect(await screen.findByRole('complementary', { name: 'Share collection' })).toBeTruthy();
  });

  it('U4 KP-1: with the Labs flag off, an owner sees no Publish', async () => {
    useFeatureFlagsStore.setState({ flags: {}, agentHarness: null });
    await openEngineering();
    useKnowledgeBaseStore.getState().setNodes([ENGINEERING]);
    await screen.findByRole('button', { name: 'Share' });
    expect(screen.queryByRole('button', { name: 'Publish' })).toBeNull();
  });

  it('U4 KP-1: with the Labs flag on, the owner opens the publications panel', async () => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_KNOWLEDGE_PUBLICATIONS: true }, agentHarness: null });
    await openEngineering();
    useKnowledgeBaseStore.getState().setNodes([ENGINEERING]);
    await screen.findByRole('button', { name: 'Share' });
    fireEvent.click(await screen.findByRole('button', { name: 'Publish' }));
    expect(await screen.findByRole('complementary', { name: 'Publications of kb-eng' })).toBeTruthy();
    useFeatureFlagsStore.setState({ flags: {}, agentHarness: null });
  });

  it('shows sharing as locked for an owner without sharing permission', async () => {
    permissions.denied.add('shareCollection');
    await openEngineering();
    useKnowledgeBaseStore.getState().setNodes([ENGINEERING]);

    fireEvent.click(await screen.findByRole('button', { name: 'Share' }));

    expect(screen.getAllByText('Locked').length).toBeGreaterThan(0);
    expect(screen.queryByRole('complementary', { name: 'Share collection' })).toBeNull();
  });

  it('opens the create-collection dialog when asked from the sidebar', async () => {
    withCollections();
    openAt('/knowledge-base');
    await screen.findByRole('row', { name: 'Engineering' });

    act(() => useKnowledgeBaseStore.setState({ pendingSidebarAction: { type: 'create-collection' } }));

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getAllByText('Create collection').length).toBeGreaterThan(0);
  });

  it('deletes a folder when asked from the sidebar', async () => {
    await openEngineering();
    api.kb.deleteNode.mockResolvedValue({});

    act(() =>
      useKnowledgeBaseStore.setState({
        pendingSidebarAction: { type: 'delete', nodeId: 'folder-designs', nodeName: 'Designs', nodeType: 'folder', rootKbId: 'kb-eng' },
      }),
    );
    const dialog = await screen.findByRole('dialog');
    typeInto(within(dialog).getByRole('textbox'), 'DELETE');
    fireEvent.click(within(dialog).getByRole('button', { name: /Delete/ }));

    await waitFor(() =>
      expect(api.kb.deleteNode).toHaveBeenCalledWith({ nodeId: 'folder-designs', nodeType: 'folder', rootKbId: 'kb-eng' }),
    );
    await waitFor(() => expect(toastTexts()).toContain('"Designs" deleted successfully'));
  });
});

describe('Knowledge base page — All Records', () => {
  const CONNECTOR_FILE = hubNode({
    id: 'rec-drive',
    name: 'Budget.xlsx',
    origin: 'CONNECTOR',
    connector: 'GOOGLE_DRIVE',
    indexingStatus: 'COMPLETED',
  });

  it('lists records from every source', async () => {
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([CONNECTOR_FILE]));
    openAt('/knowledge-base?view=all-records');

    expect(await screen.findByRole('row', { name: 'Budget.xlsx' })).toBeTruthy();
    expect(screen.getByText('All records')).toBeTruthy();
  });

  it('keeps the rows when Refresh fails, but not once access is taken away', async () => {
    withCollections();
    vi.spyOn(console, 'error').mockImplementation(() => {});
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([CONNECTOR_FILE]));
    openAt('/knowledge-base?view=all-records');
    await screen.findByRole('row', { name: 'Budget.xlsx' });
    const refreshFailing = async (statusCode: number) => {
      const calls = api.hub.getAllRootItems.mock.calls.length;
      api.hub.getAllRootItems.mockRejectedValue({ type: 'SERVER_ERROR', message: 'down', statusCode });
      fireEvent.click(screen.getByRole('button', { name: /Refresh/ }));
      await waitFor(() => expect(api.hub.getAllRootItems.mock.calls.length).toBeGreaterThan(calls));
    };

    await refreshFailing(500);
    expect(await screen.findByRole('row', { name: 'Budget.xlsx' })).toBeTruthy();
    await refreshFailing(403);
    expect(await screen.findByText('Failed to load records')).toBeTruthy();
    expect(screen.queryByRole('row', { name: 'Budget.xlsx' })).toBeNull();
  });

  it("says the list is shorter than the connector's count only once the listing that link asked for has answered", async () => {
    const fewer = /This list is shorter than the connector's count/;
    withCollections();
    // The listing the page showed last is still on the store when the link opens.
    useKnowledgeBaseStore.getState().setAllRecordsTableData(hubResponse([CONNECTOR_FILE]));
    const answers: ((value: unknown) => void)[] = [];
    api.hub.getAllRootItems.mockImplementation(() => new Promise((resolve) => { answers.push(resolve); }));
    openAt('/knowledge-base?view=all-records&connectorIds=conn-1&indexingStatus=FAILED&expected=3');
    await waitFor(() => expect(answers.length).toBeGreaterThan(0));

    expect(screen.queryByText(fewer)).toBeNull();

    const failed = hubNode({ id: 'rec-failed', name: 'Failed.xlsx', origin: 'CONNECTOR', indexingStatus: 'FAILED' });
    await act(async () => answers.forEach((answer) => answer(hubResponse([failed]))));
    expect(await screen.findByText(fewer)).toBeTruthy();
  });

  it('F5: a listing refused with 400 (Author filter) shows the normal error state, not the server text', async () => {
    withCollections();
    vi.spyOn(console, 'error').mockImplementation(() => {});
    api.hub.getAllRootItems.mockRejectedValue({ type: 'VALIDATION_ERROR', message: 'Invalid author id format', statusCode: 400 });
    openAt('/knowledge-base?view=all-records&authorIds=u-priya');

    expect(await screen.findByText('Failed to load records')).toBeTruthy();
    expect(screen.queryByText(/Invalid author id format/)).toBeNull();
    expect(api.hub.getAllRootItems.mock.calls.at(-1)?.[0]).toMatchObject({ authorIds: 'u-priya' });
  });

  it('a link with a last-modified-by filter sends modifierIds with the listing request', async () => {
    withCollections();
    openAt('/knowledge-base?view=all-records&modifierIds=u-priya');

    await waitFor(() => expect(api.hub.getAllRootItems.mock.calls.at(-1)?.[0]).toMatchObject({ modifierIds: 'u-priya' }));
  });

  it('loads the next page of all records', async () => {
    withCollections();
    const later = hubNode({ id: 'rec-later', name: 'Later.xlsx', origin: 'CONNECTOR', connector: 'GOOGLE_DRIVE' });
    api.hub.getAllRootItems.mockImplementation(async (params?: { cursor?: string }) => {
      const second = params?.cursor === 'p2';
      return hubResponse([second ? later : CONNECTOR_FILE], {
        pagination: {
          page: second ? 2 : 1,
          limit: 50,
          totalItems: 20,
          totalPages: 2,
          startIndex: second ? 11 : 1,
          endIndex: second ? 20 : 10,
          hasNext: !second,
          hasPrev: second,
          nextCursor: second ? null : 'p2',
          prevCursor: second ? 'p1' : null,
        },
      });
    });
    openAt('/knowledge-base?view=all-records');
    await screen.findByRole('row', { name: 'Budget.xlsx' });

    fireEvent.click(screen.getByText('Next'));

    expect(await screen.findByRole('row', { name: 'Later.xlsx' })).toBeTruthy();
    expect(api.hub.getAllRootItems).toHaveBeenLastCalledWith(
      expect.objectContaining({ cursor: 'p2' }),
      expect.anything(),
    );
  });

  it('says "at least" for a long list, then the exact total once it is counted, also on the next page', async () => {
    withCollections();
    let count: () => void = () => {};
    const page = { limit: 50, totalItems: 10_000, totalCapped: true, exactTotalAvailable: true, hasNext: true };
    api.hub.getAllRootItems.mockImplementation(async (params?: { cursor?: string; include?: string }) => {
      if (params?.include === 'exactTotal') {
        await new Promise<void>((resolve) => (count = resolve));
        return hubResponse([CONNECTOR_FILE], { pagination: { ...page, totalItems: 4_355_491, totalCapped: false, exactTotalAvailable: false, hasPrev: false } });
      }
      return hubResponse([CONNECTOR_FILE], { pagination: params?.cursor
        ? { ...page, startIndex: 51, endIndex: 100, hasPrev: true, nextCursor: 'p3', prevCursor: 'p1' }
        : { ...page, startIndex: 1, endIndex: 50, hasPrev: false, nextCursor: 'p2', prevCursor: null } });
    });
    openAt('/knowledge-base?view=all-records');
    expect(await screen.findByText('Showing 1-50 of at least 10,000')).toBeTruthy();

    await act(async () => count());
    expect(await screen.findByText('Showing 1-50 of 4,355,491')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /Next/ }));
    expect(await screen.findByText('Showing 51-100 of 4,355,491')).toBeTruthy();
    expect(api.hub.getAllRootItems.mock.calls.filter(([params]) => params?.include === 'exactTotal')).toHaveLength(1);
  });

  it.each([
    ['a filter', () => useKnowledgeBaseStore.getState().setAllRecordsFilter({ authorIds: ['u-priya'] })],
    ['a search', () => useKnowledgeBaseStore.getState().setAllRecordsSearchQuery('budget')],
  ])('does not go on from the old list when Next is pressed before the list for %s has come', async (_name, narrow) => {
    withCollections();
    let answer: () => void = () => {};
    const page = { page: 1, limit: 50, totalItems: 60, totalPages: 2, startIndex: 1, endIndex: 50, hasNext: true, hasPrev: false, prevCursor: null };
    api.hub.getAllRootItems.mockImplementation(async (params?: { cursor?: string; authorIds?: string; q?: string }) => {
      if (params?.cursor) return hubResponse([CONNECTOR_FILE], { pagination: { ...page, page: 2, hasNext: false, nextCursor: null } });
      if (!params?.authorIds && !params?.q) return hubResponse([CONNECTOR_FILE], { pagination: { ...page, nextCursor: 'unfiltered2' } });
      await new Promise<void>((resolve) => (answer = resolve));
      return hubResponse([CONNECTOR_FILE], { pagination: { ...page, nextCursor: 'filtered2' } });
    });
    openAt('/knowledge-base?view=all-records');
    await screen.findByRole('row', { name: 'Budget.xlsx' });

    act(narrow);
    fireEvent.click(screen.getByRole('button', { name: /Next/ }));

    await waitFor(() => expect(api.hub.getAllRootItems.mock.calls.length).toBe(2));
    expect(api.hub.getAllRootItems.mock.calls[1][0]).not.toHaveProperty('cursor');
    await act(async () => answer());
    await waitFor(() => expect(useKnowledgeBaseStore.getState().isLoadingAllRecordsTable).toBe(false));

    fireEvent.click(screen.getByRole('button', { name: /Next/ }));
    await waitFor(() => expect(api.hub.getAllRootItems.mock.calls.at(-1)?.[0]).toMatchObject({ cursor: 'filtered2' }));
    expect(api.hub.getAllRootItems).not.toHaveBeenCalledWith(expect.objectContaining({ cursor: 'unfiltered2' }), expect.anything());
  });

  it('goes on from an empty page that says more follows instead of showing no records', async () => {
    withCollections();
    const later = hubNode({ id: 'rec-later', name: 'Later.xlsx', origin: 'CONNECTOR', connector: 'GOOGLE_DRIVE' });
    api.hub.getAllRootItems.mockImplementation(async (params?: { cursor?: string }) => {
      const second = params?.cursor === 'scan2';
      return hubResponse(second ? [later] : [], {
        pagination: {
          page: 1,
          limit: 50,
          totalItems: 1,
          totalPages: 1,
          hasNext: !second,
          hasPrev: false,
          nextCursor: second ? null : 'scan2',
          prevCursor: null,
        },
      });
    });
    openAt('/knowledge-base?view=all-records');

    expect(await screen.findByRole('row', { name: 'Later.xlsx' })).toBeTruthy();
    expect(api.hub.getAllRootItems).toHaveBeenCalledWith(expect.objectContaining({ cursor: 'scan2' }), expect.anything());
  });

  it('says that sources still being prepared are not listed yet, so the list does not look complete', async () => {
    withCollections();
    const one = hubNode({ id: 'rec-one', name: 'One.xlsx', origin: 'CONNECTOR', connector: 'GOOGLE_DRIVE' });
    api.hub.getAllRootItems.mockResolvedValue({ ...hubResponse([one]), notReady: ['app-2'] });
    openAt('/knowledge-base?view=all-records');

    expect(await screen.findByRole('row', { name: 'One.xlsx' })).toBeTruthy();
    expect((await screen.findByRole('status')).textContent).toContain('still being prepared');
  });

  const emptyPage = (nextCursor: string | null, extra: Record<string, unknown> = {}) =>
    hubResponse([], {
      pagination: { page: 1, limit: 50, totalItems: 0, totalPages: 0, hasNext: nextCursor !== null, hasPrev: false, nextCursor, prevCursor: null, ...extra },
    });

  it('treats an empty page that hands back the cursor it was asked with as the end, not a stall', async () => {
    withCollections();
    api.hub.getAllRootItems.mockImplementation(async (params?: { cursor?: string }) => (params?.cursor === 'same' ? emptyPage('same') : emptyPage('same')));
    openAt('/knowledge-base?view=all-records');
    await waitFor(() => expect(api.hub.getAllRootItems).toHaveBeenCalledWith(expect.objectContaining({ cursor: 'same' }), expect.anything()));
    await new Promise((r) => setTimeout(r, 150));
    expect(api.hub.getAllRootItems.mock.calls.length).toBeLessThanOrEqual(3);      // the first page, the page of 'same', and no more
  });

  it('stops going on from empty pages after a bounded number of them', async () => {
    withCollections();
    let n = 0;
    api.hub.getAllRootItems.mockImplementation(async () => emptyPage(`c${++n}`));
    openAt('/knowledge-base?view=all-records');
    await waitFor(() => expect(api.hub.getAllRootItems.mock.calls.length).toBeGreaterThan(5));
    await new Promise((r) => setTimeout(r, 300));
    const calls = api.hub.getAllRootItems.mock.calls.length;
    expect(calls).toBeLessThanOrEqual(25);
    await new Promise((r) => setTimeout(r, 200));
    expect(api.hub.getAllRootItems.mock.calls.length).toBe(calls);
  });

  it('keeps the cursors of an empty page it goes on from', async () => {
    withCollections();
    let release: (v: unknown) => void = () => {};
    api.hub.getAllRootItems.mockImplementation(async (params?: { cursor?: string }) =>
      params?.cursor === 'ahead' ? new Promise((r) => { release = r; }) : emptyPage('ahead', { hasPrev: true, prevCursor: 'back1' }));
    openAt('/knowledge-base?view=all-records');
    await waitFor(() => expect(api.hub.getAllRootItems).toHaveBeenCalledWith(expect.objectContaining({ cursor: 'ahead' }), expect.anything()));
    expect(useKnowledgeBaseStore.getState().allRecordsPagination.prevCursor).toBe('back1');
    release(hubResponse([CONNECTOR_FILE]));
  });

  it('an Author filter that finds nothing says nothing by those authors is in what you can access', async () => {
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(emptyPage(null));
    openAt('/knowledge-base?view=all-records&authorIds=u-bo');
    expect(await screen.findByText(
      'Nothing by the chosen authors matches these filters. Choose other authors or clear the filters.')).toBeTruthy();
    cleanup();
    openAt('/knowledge-base?view=all-records&recordTypes=FILE');
    expect(await screen.findByText('Select a different source or adjust your filters')).toBeTruthy();
    expect(screen.queryByText(/Nothing by the chosen authors/)).toBeNull();
  });

  it('offers Next on the empty state once it stops going on from empty pages, and Next goes on', async () => {
    withCollections();
    const later = hubNode({ id: 'rec-later', name: 'Later.xlsx', origin: 'CONNECTOR', connector: 'GOOGLE_DRIVE' });
    api.hub.getAllRootItems.mockImplementation(async (params?: { cursor?: string }) =>
      params?.cursor === 'c21' ? hubResponse([later]) : emptyPage(`c${Number(params?.cursor?.slice(1) ?? 0) + 1}`));
    openAt('/knowledge-base?view=all-records');
    await waitFor(() => expect(api.hub.getAllRootItems).toHaveBeenCalledWith(expect.objectContaining({ cursor: 'c20' }), expect.anything()));
    expect(await screen.findByText('No items on this page. More may follow.')).toBeTruthy();
    expect(api.hub.getAllRootItems).not.toHaveBeenCalledWith(expect.objectContaining({ cursor: 'c21' }), expect.anything());
    // The footer sits beside the empty body, not in it, and the body may shrink below its content: a short viewport clips the body, never the footer.
    const next = await screen.findByRole('button', { name: /Next/ });
    const body = screen.getByTestId('kb-empty-state');
    expect(body.contains(next)).toBe(false);
    expect(body.style.minHeight).toBe('0');

    fireEvent.click(next);

    expect(await screen.findByRole('row', { name: 'Later.xlsx' })).toBeTruthy();
  });

  it('starts again from the first page when a cursor is refused, and a first page that is not ready is retried a few times, not for ever', async () => {
    withCollections();
    api.hub.getAllRootItems.mockImplementation(async (params?: { cursor?: string }) => {
      if (params?.cursor === 'n2') throw { type: 'VALIDATION_ERROR', message: 'start the listing from its first page', statusCode: 400 };
      if (api.hub.getAllRootItems.mock.calls.length > 1) {
        throw { type: 'SERVER_ERROR', message: 'This source is still being prepared.', statusCode: 503, originalError: { response: { headers: { 'retry-after': '1' } } } };
      }
      return hubResponse([CONNECTOR_FILE], { pagination: { page: 1, limit: 50, totalItems: 60, totalPages: 2, startIndex: 1, endIndex: 50, hasNext: true, hasPrev: false, nextCursor: 'n2', prevCursor: null } });
    });
    openAt('/knowledge-base?view=all-records');
    await screen.findByRole('row', { name: 'Budget.xlsx' });

    fireEvent.click(screen.getByRole('button', { name: /Next/ }));

    await waitFor(() => expect(api.hub.getAllRootItems.mock.calls.length).toBeGreaterThanOrEqual(3));
    expect(api.hub.getAllRootItems.mock.calls[2][0]).not.toHaveProperty('cursor');      // the refused cursor is dropped: the listing starts again
    expect(await screen.findByText(/busy right now/)).toBeTruthy();
    // the first page, the refused cursor, the first page again and three retries of it, a second apart; then no more
    await waitFor(() => expect(api.hub.getAllRootItems.mock.calls.length).toBe(6), { timeout: 8000 });
    await new Promise((r) => setTimeout(r, 2500));
    expect(api.hub.getAllRootItems.mock.calls.length).toBe(6);
    expect(api.hub.getAllRootItems.mock.calls.slice(2).every(([params]) => !(params as { cursor?: string })?.cursor)).toBe(true);
  }, 20000);

  it('goes on backwards from an empty page reached by Previous', async () => {
    withCollections();
    const earlier = hubNode({ id: 'rec-earlier', name: 'Earlier.xlsx', origin: 'CONNECTOR', connector: 'GOOGLE_DRIVE' });
    api.hub.getAllRootItems.mockImplementation(async (params?: { cursor?: string }) => {
      if (params?.cursor === 'back1') return emptyPage('ahead', { hasPrev: true, prevCursor: 'back2' });
      if (params?.cursor === 'back2') return hubResponse([earlier]);
      if (params?.cursor === 'ahead') return hubResponse([CONNECTOR_FILE]);
      return hubResponse([CONNECTOR_FILE], { pagination: { page: 2, limit: 50, totalItems: 2, totalPages: 2, startIndex: 51, endIndex: 51, hasNext: false, hasPrev: true, nextCursor: null, prevCursor: 'back1' } });
    });
    openAt('/knowledge-base?view=all-records');
    await screen.findByRole('row', { name: 'Budget.xlsx' });

    fireEvent.click(screen.getByRole('button', { name: /Previous/ }));

    expect(await screen.findByRole('row', { name: 'Earlier.xlsx' })).toBeTruthy();
    expect(api.hub.getAllRootItems).toHaveBeenCalledWith(expect.objectContaining({ cursor: 'back2' }), expect.anything());
    expect(api.hub.getAllRootItems).not.toHaveBeenCalledWith(expect.objectContaining({ cursor: 'ahead' }), expect.anything());
  });

  it('requests the next page number when the response has no cursor', async () => {
    withCollections();
    const later = hubNode({ id: 'rec-later', name: 'Later.xlsx', origin: 'CONNECTOR', connector: 'GOOGLE_DRIVE' });
    api.hub.getAllRootItems.mockImplementation(async (params?: { page?: number }) => {
      const second = params?.page === 2;
      return hubResponse([second ? later : CONNECTOR_FILE], {
        pagination: {
          page: second ? 2 : 1,
          limit: 50,
          totalItems: 20,
          totalPages: 2,
          startIndex: second ? 11 : 1,
          endIndex: second ? 20 : 10,
          hasNext: !second,
          hasPrev: second,
        },
      });
    });
    openAt('/knowledge-base?view=all-records');
    await screen.findByRole('row', { name: 'Budget.xlsx' });

    fireEvent.click(screen.getByText('Next'));

    expect(await screen.findByRole('row', { name: 'Later.xlsx' })).toBeTruthy();
    expect(api.hub.getAllRootItems).toHaveBeenLastCalledWith(
      expect.objectContaining({ page: 2 }),
      expect.anything(),
    );
  });

  it('shows an error with a Try again button that reloads the records', async () => {
    withCollections();
    api.hub.getAllRootItems.mockRejectedValueOnce(new Error('offline')).mockResolvedValue(hubResponse([CONNECTOR_FILE]));
    openAt('/knowledge-base?view=all-records');

    fireEvent.click(await screen.findByRole('button', { name: /Try again/ }));

    expect(await screen.findByRole('row', { name: 'Budget.xlsx' })).toBeTruthy();
  });

  it('opens a connector folder from the list', async () => {
    withCollections();
    const driveFolder = hubNode({ id: 'rg-drive', name: 'Shared Drive', nodeType: 'recordGroup', origin: 'CONNECTOR', hasChildren: true });
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([driveFolder]));
    api.hub.loadFolderData.mockResolvedValue(
      folderResponse({ id: 'rg-drive', name: 'Shared Drive', nodeType: 'folder' }, [{ id: 'rg-drive', name: 'Shared Drive', nodeType: 'recordGroup' }], [CONNECTOR_FILE]),
    );
    openAt('/knowledge-base?view=all-records');

    fireEvent.click(await screen.findByRole('row', { name: 'Shared Drive' }));

    expect(await screen.findByRole('row', { name: 'Budget.xlsx' })).toBeTruthy();
    expect(api.hub.loadFolderData).toHaveBeenCalledWith(
      'recordGroup',
      'rg-drive',
      expect.any(Object),
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(currentUrl()).toContain('view=all-records');
  });

  it('reindexes the rows ticked on every page, as many as the bar counts', async () => {
    withCollections();
    const FIRST = hubNode({ id: 'rec-a', name: 'A.xlsx', origin: 'CONNECTOR', connector: 'GOOGLE_DRIVE', parentId: 'rg-drive' });
    const SECOND = hubNode({ id: 'rec-b', name: 'B.xlsx', origin: 'CONNECTOR', connector: 'GOOGLE_DRIVE', parentId: 'rg-drive' });
    api.hub.loadFolderData.mockImplementation(pagedByCursor(async (_type: string, _id: string, params: { page: number }) => {
      const page = folderResponse(
        { id: 'rg-drive', name: 'Shared Drive', nodeType: 'recordGroup' },
        [{ id: 'rg-drive', name: 'Shared Drive', nodeType: 'recordGroup' }],
        [params.page === 1 ? FIRST : SECOND],
      );
      page.pagination = {
        page: params.page,
        limit: 50,
        totalItems: 100,
        totalPages: 2,
        startIndex: (params.page - 1) * 50 + 1,
        endIndex: params.page * 50,
        hasNext: params.page < 2,
        hasPrev: params.page > 1,
      };
      return page;
    }, 2));
    api.kb.bulkReindex.mockResolvedValue([
      { status: 'fulfilled', value: {} },
      { status: 'fulfilled', value: {} },
    ]);
    openAt('/knowledge-base?view=all-records&nodeType=recordGroup&nodeId=rg-drive');
    await screen.findByRole('row', { name: 'A.xlsx' });
    // Browsing a source's tree, where the bar offers Re-index.
    act(() => useKnowledgeBaseStore.setState({ allRecordsSidebarSelection: { type: 'explorer' } }));
    fireEvent.click(within(row('A.xlsx')).getByRole('checkbox'));
    fireEvent.click(screen.getByText('Next'));
    fireEvent.click(within(await screen.findByRole('row', { name: 'B.xlsx' })).getByRole('checkbox'));
    const bar = (await screen.findByText('2 selected')).parentElement!;

    fireEvent.click(within(bar).getByRole('button', { name: /Reindex/ }));

    await waitFor(() =>
      expect(api.kb.bulkReindex).toHaveBeenCalledWith([
        expect.objectContaining({ id: 'rec-a' }),
        expect.objectContaining({ id: 'rec-b' }),
      ]),
    );
  });

  it('fills the tree of a source folder from its complete listing, but never an app, whose tree lives elsewhere', async () => {
    withCollections();
    const folder = hubNode({ id: 'fold-1', name: 'Reports', nodeType: 'folder', parentId: 'rg-drive' });
    api.hub.loadFolderData.mockResolvedValue(hubResponse([folder]));

    const first = openAt('/knowledge-base?view=all-records&nodeType=recordGroup&nodeId=rg-drive');
    await screen.findByRole('row', { name: 'Reports' });
    expect(useKnowledgeBaseStore.getState().nodeChildrenCache.get('rg-drive')?.map((n) => n.id)).toEqual(['fold-1']);
    first.unmount();

    openAt('/knowledge-base?view=all-records&nodeType=app&nodeId=app-drive');
    await waitFor(() => expect(api.hub.loadFolderData).toHaveBeenCalledWith('app', 'app-drive', expect.anything(), expect.anything()));
    await screen.findByRole('row', { name: 'Reports' });

    expect(useKnowledgeBaseStore.getState().nodeChildrenCache.has('app-drive')).toBe(false);
    expect(useKnowledgeBaseStore.getState().appChildrenCache.has('app-drive')).toBe(false);
  });

  it('scopes a question from the chat box to the connectors the filter bar picked', async () => {
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([CONNECTOR_FILE]));
    openAt('/knowledge-base?view=all-records');
    await screen.findByRole('row', { name: 'Budget.xlsx' });
    act(() => {
      useKnowledgeBaseStore.setState((state) => {
        state.allRecordsFilter = { connectorIds: ['app-drive'], indexingStatus: ['FAILED'] };
        state.allRecordsTableData!.filters = {
          applied: {},
          available: {
            nodeTypes: [],
            recordTypes: [],
            origins: [],
            indexingStatus: [],
            connectors: [{ id: 'app-drive', label: 'Drive', connectorType: 'GOOGLE_DRIVE' }],
          },
        } as never;
      });
    });

    typeInto(screen.getByPlaceholderText(/Ask/), 'what is the budget?');
    fireEvent.keyDown(screen.getByPlaceholderText(/Ask/), { key: 'Enter' });

    expect(router.push).toHaveBeenCalledWith('/chat');
    expect(usePendingChatStore.getState().pending?.pageContext.selectedNodes).toEqual([
      { id: 'app-drive', name: 'Drive', nodeType: 'app', connector: 'GOOGLE_DRIVE' },
    ]);
  });

  it('searches across all records', async () => {
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([CONNECTOR_FILE]));
    openAt('/knowledge-base?view=all-records');
    await screen.findByRole('row', { name: 'Budget.xlsx' });

    fireEvent.click(screen.getByRole('button', { name: /Find/ }));
    typeInto(screen.getByPlaceholderText('eg: Sales Docs'), 'budget');

    await waitFor(() =>
      expect(api.hub.getAllRootItems).toHaveBeenLastCalledWith(
        expect.objectContaining({ q: 'budget' }),
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      ),
    );

    const searchButtons = within(screen.getByPlaceholderText('eg: Sales Docs').parentElement!.parentElement!).getAllByRole('button');
    fireEvent.click(searchButtons[searchButtons.length - 1]);
    await waitFor(() =>
      expect(api.hub.getAllRootItems).toHaveBeenLastCalledWith(
        expect.not.objectContaining({ q: 'budget' }),
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      ),
    );
  });

  it('sorts by file name from the column header, ascending then descending', async () => {
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([CONNECTOR_FILE]));
    openAt('/knowledge-base?view=all-records');
    await screen.findByRole('row', { name: 'Budget.xlsx' });
    const lastSort = () => {
      const [params] = api.hub.getAllRootItems.mock.calls.at(-1)!;
      return { sortBy: params.sortBy, sortOrder: params.sortOrder };
    };
    expect(lastSort()).toEqual({ sortBy: 'updatedAt', sortOrder: 'desc' });

    fireEvent.click(screen.getByRole('button', { name: 'File name' }));
    await waitFor(() => expect(lastSort()).toEqual({ sortBy: 'name', sortOrder: 'asc' }));
    expect(useKnowledgeBaseStore.getState().allRecordsSort).toEqual({ field: 'name', order: 'asc' });
    await waitFor(() => expect(currentUrl()).toContain('sortField=name'));

    fireEvent.click(screen.getByRole('button', { name: 'File name' }));
    await waitFor(() => expect(lastSort()).toEqual({ sortBy: 'name', sortOrder: 'desc' }));
    expect(useKnowledgeBaseStore.getState().allRecordsSort).toEqual({ field: 'name', order: 'desc' });
  });

  it('tells assistive tech which column the records are sorted by, and which way', async () => {
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([CONNECTOR_FILE]));
    openAt('/knowledge-base?view=all-records');
    await screen.findByRole('row', { name: 'Budget.xlsx' });
    const sortState = (label: string) => screen.getByRole('columnheader', { name: label }).getAttribute('aria-sort');

    // The button is named by its label alone, not by the icon's ligature text.
    expect(screen.getByRole('button', { name: 'Updated' })).toBeTruthy();
    expect([sortState('File name'), sortState('Updated'), sortState('Size')]).toEqual(['none', 'descending', 'none']);

    fireEvent.click(screen.getByRole('button', { name: 'File name' }));
    await waitFor(() => expect(sortState('File name')).toBe('ascending'));
    expect(sortState('Updated')).toBe('none');

    fireEvent.click(screen.getByRole('button', { name: 'File name' }));
    await waitFor(() => expect(sortState('File name')).toBe('descending'));
    // A column that cannot sort states no order at all.
    expect(screen.getByRole('columnheader', { name: 'Status' }).hasAttribute('aria-sort')).toBe(false);
  });

  it.each([
    ['a sort the records API refuses', 'indexingStatus', { sortBy: 'updatedAt', sortOrder: 'asc' }],
    ['the source sort', 'origin', { sortBy: 'origin', sortOrder: 'asc' }],
  ])('opens a link with %s as the sort it can serve', async (_what, field, expected) => {
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([CONNECTOR_FILE]));
    openAt(`/knowledge-base?view=all-records&sortField=${field}&sortOrder=asc`);
    await screen.findByRole('row', { name: 'Budget.xlsx' });

    const [params] = api.hub.getAllRootItems.mock.calls.at(-1)!;
    expect({ sortBy: params.sortBy, sortOrder: params.sortOrder }).toEqual(expected);
  });

  it('shows the latest filter results when an earlier request finishes last', async () => {
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([CONNECTOR_FILE]));
    openAt('/knowledge-base?view=all-records');
    await screen.findByRole('row', { name: 'Budget.xlsx' });

    const pending: { resolve: (value: unknown) => void; signal?: AbortSignal }[] = [];
    api.hub.getAllRootItems.mockImplementation((_params, options?: { signal?: AbortSignal }) =>
      new Promise((resolve) => {
        pending.push({ resolve, signal: options?.signal });
      }),
    );

    act(() => {
      useKnowledgeBaseStore.getState().setAllRecordsFilter({ indexingStatus: ['QUEUED'] });
    });
    await waitFor(() => expect(pending).toHaveLength(1));

    act(() => {
      useKnowledgeBaseStore.getState().setAllRecordsFilter({ indexingStatus: ['IN_PROGRESS'] });
    });
    await waitFor(() => expect(pending).toHaveLength(2));

    expect(pending[0].signal?.aborted).toBe(true);
    expect(pending[1].signal?.aborted).toBe(false);
    expect(screen.getByRole('status')).toBeTruthy();

    const newer = hubNode({ id: 'rec-new', name: 'Newer.pdf', origin: 'CONNECTOR' });
    const stale = hubNode({ id: 'rec-stale', name: 'Stale.pdf', origin: 'CONNECTOR' });

    await act(async () => {
      pending[1].resolve(hubResponse([newer]));
    });

    expect(await screen.findByRole('row', { name: 'Newer.pdf' })).toBeTruthy();
    expect(screen.queryByRole('status')).toBeNull();

    await act(async () => {
      pending[0].resolve(hubResponse([stale]));
    });

    expect(screen.queryByRole('row', { name: 'Stale.pdf' })).toBeNull();
    expect(screen.getByRole('row', { name: 'Newer.pdf' })).toBeTruthy();
  });
});


describe('Knowledge base sidebar — folders stay usable after the collection list changes', () => {
  const SPECS_DIR = hubNode({ id: 'folder-specs', name: 'Specs', nodeType: 'folder', parentId: 'kb-eng', hasChildren: true });
  const MOCKUPS = hubNode({ id: 'folder-mockups', name: 'Mockups', nodeType: 'folder', parentId: 'folder-designs' });
  const DRAFTS = hubNode({ id: 'folder-drafts', name: 'Drafts', nodeType: 'folder', parentId: 'folder-specs' });

  let sidebar: HTMLElement = document.body;

  function sidebarChevron(name: string): HTMLElement {
    for (const label of within(sidebar).getAllByText(name)) {
      let el: HTMLElement | null = label;
      for (let depth = 0; depth < 6 && el; depth += 1) {
        el = el.parentElement;
        const icon = el
          ? Array.from(el.querySelectorAll('span')).find((span) => ['chevron_right', 'expand_more'].includes(span.textContent ?? ''))
          : undefined;
        if (icon?.parentElement) return icon.parentElement;
      }
    }
    throw new Error(`no expand control next to "${name}" in the sidebar`);
  }

  async function renameInSidebar(from: string, to: string) {
    const item = within(sidebar).getByText(from).closest('[class*="rt-Flex"]')!.parentElement!;
    fireEvent.mouseEnter(item);
    const trigger = within(item).getAllByRole('button').at(-1)!;
    await act(async () => {
      trigger.focus();
      trigger.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    });
    fireEvent.click(within(screen.getByRole('menu')).getByRole('menuitem', { name: /Rename$/ }));
    const input = within(sidebar).getByDisplayValue(from);
    fireEvent.change(input, { target: { value: to } });
    await act(async () => {
      fireEvent.keyDown(input, { key: 'Enter' });
    });
  }

  function openEngineeringWithSidebar() {
    api.hub.loadFolderData.mockResolvedValue(engineeringContents([DESIGNS, SPECS_DIR]));
    nav.current!.reset('/knowledge-base?nodeType=app&nodeId=kb-eng');
    const view = renderInTheme(
      <>
        <div data-testid="sidebar-slot">
          <KnowledgeBaseSidebarSlot />
        </div>
        <KnowledgeBasePage />
      </>,
    );
    sidebar = within(view.container).getByTestId('sidebar-slot');
  }

  it("says why a sidebar rename was refused, in the server's words", async () => {
    withCollections([ENGINEERING]);
    api.hub.getNodeChildren.mockImplementation(async () => hubResponse([DESIGNS, SPECS_DIR]));
    api.kb.renameNode.mockRejectedValue(
      serverRefusal(409, nodeError('HTTP_CONFLICT', 'A folder named Archive already exists here', 'req-ren-1')),
    );
    openEngineeringWithSidebar();
    await waitFor(() => expect(childIdsOf('kb-eng')).toEqual(['folder-designs', 'folder-specs']));

    await renameInSidebar('Specs', 'Archive');

    await waitFor(() =>
      expect(toastTexts()).toContain('Failed to rename — A folder named Archive already exists here. Reference: req-ren-1'),
    );
    expect(toastTexts()).not.toContain('Folder renamed successfully');
  });

  it('says a sidebar rename worked when only the list reload fails', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    withCollections([ENGINEERING]);
    api.hub.getNodeChildren.mockImplementation(async () => hubResponse([DESIGNS, SPECS_DIR]));
    api.kb.renameNode.mockImplementation(async () => {
      api.hub.getNavigationNodes.mockRejectedValue(new Error('offline'));
      return {};
    });
    openEngineeringWithSidebar();
    await waitFor(() => expect(childIdsOf('kb-eng')).toEqual(['folder-designs', 'folder-specs']));

    await renameInSidebar('Specs', 'Specifications');

    await waitFor(() =>
      expect(toastTexts()).toContain(
        "Couldn't update the list — The folder was renamed, but the list didn't refresh. Refresh the page to see the latest list.",
      ),
    );
    expect(toastTexts()).toContain('Folder renamed successfully');
    expect(toastTexts()).not.toContain('Failed to rename');
  });

  function openWithSidebarAt(url: string) {
    nav.current!.reset(url);
    const view = renderInTheme(
      <>
        <div data-testid="sidebar-slot">
          <KnowledgeBaseSidebarSlot />
        </div>
        <KnowledgeBasePage />
      </>,
    );
    sidebar = within(view.container).getByTestId('sidebar-slot');
  }

  function numberedFolders(count: number, parentId: string, prefix = 'Folder') {
    return Array.from({ length: count }, (_, i) =>
      hubNode({
        id: `${parentId}-f${i}`,
        name: `${prefix} ${String(i).padStart(2, '0')}`,
        nodeType: 'folder',
        parentId,
        updatedAt: i,
      }),
    );
  }

  /** The table's first page of a collection with more children than fit on it. */
  function engineeringFirstPage(items: KnowledgeHubNode[]) {
    const response = engineeringContents(items);
    return { ...response, pagination: { ...response.pagination!, hasNext: true, nextCursor: 'p2' } };
  }

  function childRequests(id: string) {
    return api.hub.getNodeChildren.mock.calls
      .filter(([, requested]) => requested === id)
      .map(([, , params]) => ({ page: params?.page, limit: params?.limit, sortBy: params?.sortBy }));
  }

  it('lists a collection opened from the page by name, 20 at a time, and loads the rest on request', async () => {
    const folders = numberedFolders(30, 'kb-eng');
    withCollections([ENGINEERING]);
    api.hub.getNodeChildren.mockImplementation(hubChildrenFake(() => ({ 'kb-eng': folders })));
    api.hub.loadFolderData.mockResolvedValue(engineeringFirstPage(folders.slice(0, 3)));
    openWithSidebarAt('/knowledge-base?nodeType=app&nodeId=kb-eng');

    await waitFor(() => expect(childIdsOf('kb-eng')).toEqual(folders.slice(0, 20).map((f) => f.id)));
    expect(childRequests('kb-eng')).toEqual([{ page: 1, limit: 20, sortBy: 'name' }]);
    expect(within(sidebar).getByRole('button', { name: /load more/i })).toBeTruthy();

    await act(async () => {
      await loadMoreNodeChildrenPage('kb-eng');
    });
    expect(childIdsOf('kb-eng')).toEqual(folders.map((f) => f.id));
  });

  it('says why "load more" failed when the server refuses the listing', async () => {
    const folders = numberedFolders(30, 'kb-eng');
    withCollections([ENGINEERING]);
    api.hub.getNodeChildren.mockImplementation(hubChildrenFake(() => ({ 'kb-eng': folders })));
    api.hub.loadFolderData.mockResolvedValue(engineeringFirstPage(folders.slice(0, 3)));
    openWithSidebarAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
    await waitFor(() => expect(childIdsOf('kb-eng')).toEqual(folders.slice(0, 20).map((f) => f.id)));

    vi.spyOn(console, 'error').mockImplementation(() => {});
    api.hub.getNodeChildren.mockRejectedValue(
      serverRefusal(422, nodeError('HTTP_UNPROCESSABLE_ENTITY', 'This folder has too many items to list. Narrow it with a filter.')),
    );
    await act(async () => {
      await loadMoreNodeChildrenPage('kb-eng');
    });
    expect(toastTexts()).toContain('Could not load more items — This folder has too many items to list. Narrow it with a filter.');
  });

  it('lists a small collection once: the sidebar reuses the table listing', async () => {
    withCollections([ENGINEERING]);
    api.hub.getNodeChildren.mockImplementation(hubChildrenFake(() => ({ 'kb-eng': [DESIGNS, SPECS_DIR] })));
    api.hub.loadFolderData.mockResolvedValue(engineeringContents([SPEC, SPECS_DIR, DESIGNS]));
    openWithSidebarAt('/knowledge-base?nodeType=app&nodeId=kb-eng');

    await waitFor(() => expect(childIdsOf('kb-eng')).toEqual(['folder-designs', 'folder-specs']));
    expect(within(sidebar).getByText('Specs')).toBeTruthy();
    expect(childRequests('kb-eng')).toEqual([]);
  });

  it('keeps every folder shown and the renamed one in view after a sidebar rename', async () => {
    let renamed = false;
    const folders = numberedFolders(70, 'kb-eng');
    withCollections([ENGINEERING]);
    api.hub.getNodeChildren.mockImplementation(
      hubChildrenFake(() => ({
        'kb-eng': folders.map((f) => (renamed && f.id === 'kb-eng-f5' ? { ...f, name: 'Zz archive' } : f)),
      })),
    );
    api.kb.renameNode.mockImplementation(async () => {
      renamed = true;
      return {};
    });
    api.hub.loadFolderData.mockResolvedValue(engineeringFirstPage(folders.slice(0, 3)));
    openWithSidebarAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
    await waitFor(() => expect(childIdsOf('kb-eng')).toHaveLength(20));
    await act(async () => {
      await loadMoreNodeChildrenPage('kb-eng');
    });
    const shownBefore = childIdsOf('kb-eng');
    expect(shownBefore).toHaveLength(40);
    api.hub.getNodeChildren.mockClear();

    await renameInSidebar('Folder 05', 'Zz archive');

    await waitFor(() => expect(within(sidebar).getByText('Zz archive')).toBeTruthy());
    expect(childIdsOf('kb-eng')).toEqual(expect.arrayContaining(shownBefore));
    expect(childRequests('kb-eng').every((r) => r.limit === 20 && r.sortBy === 'name')).toBe(true);
    expect(useKnowledgeBaseStore.getState().nodeChildrenPagination.get('kb-eng')).toEqual(
      expect.objectContaining({ hasNext: false }),
    );
  });

  it('shows the next folder on the page\'s path even when it sorts past the first page', async () => {
    const designsChildren = numberedFolders(45, 'folder-designs', 'Draft');
    const deep = designsChildren[42];
    withCollections([ENGINEERING]);
    api.hub.getNodeChildren.mockImplementation(
      hubChildrenFake(() => ({ 'kb-eng': [DESIGNS, SPECS_DIR], 'folder-designs': designsChildren })),
    );
    api.hub.loadFolderData.mockResolvedValue(
      folderResponse(
        { id: deep.id, name: deep.name, nodeType: 'folder' },
        [
          { id: 'kb-eng', name: 'Engineering', nodeType: 'app' },
          { id: 'folder-designs', name: 'Designs', nodeType: 'folder' },
          { id: deep.id, name: deep.name, nodeType: 'folder' },
        ],
        [],
      ),
    );
    openWithSidebarAt(`/knowledge-base?nodeType=folder&nodeId=${deep.id}`);

    await waitFor(() => expect(childIdsOf('folder-designs')).toContain(deep.id));
    expect(within(sidebar).getByText(deep.name)).toBeTruthy();
    const firstPages = childRequests('folder-designs').filter((r) => r.page === 1);
    expect(firstPages).toEqual([{ page: 1, limit: 20, sortBy: 'name' }]);
    expect(childRequests('folder-designs').every((r) => r.limit === 20 && r.sortBy === 'name')).toBe(true);
  });

  it('asks for a folder once when the page and the sidebar open it together', async () => {
    const drafts = numberedFolders(30, 'folder-designs', 'Draft');
    let release: () => void = () => {};
    const fake = hubChildrenFake(() => ({ 'kb-eng': [DESIGNS, SPECS_DIR], 'folder-designs': drafts }));
    let held = true;
    api.hub.getNodeChildren.mockImplementation(async (type: string, id: string, params: Record<string, unknown> = {}) => {
      if (id === 'folder-designs' && held) await new Promise<void>((resolve) => { release = resolve; });
      return fake(type, id, params);
    });
    withCollections([ENGINEERING]);
    api.hub.loadFolderData.mockResolvedValue(
      folderResponse(
        { id: 'folder-mockups', name: 'Mockups', nodeType: 'folder' },
        [
          { id: 'kb-eng', name: 'Engineering', nodeType: 'app' },
          { id: 'folder-designs', name: 'Designs', nodeType: 'folder' },
          { id: 'folder-mockups', name: 'Mockups', nodeType: 'folder' },
        ],
        [],
      ),
    );
    openWithSidebarAt('/knowledge-base?nodeType=folder&nodeId=folder-mockups');

    await waitFor(() => expect(childRequests('folder-designs')).toHaveLength(1));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(childRequests('folder-designs')).toHaveLength(1);
    held = false;
    await act(async () => {
      release();
    });
    await waitFor(() => expect(childIdsOf('folder-designs')).toHaveLength(30));
    expect(childRequests('folder-designs')).toEqual([
      { page: 1, limit: 20, sortBy: 'name' },
      { page: 2, limit: 20, sortBy: 'name' },
    ]);
    expect(useKnowledgeBaseStore.getState().nodeChildrenPagination.get('folder-designs')).toEqual(
      expect.objectContaining({ hasNext: false }),
    );
  });

  it('keeps open subfolders in the sidebar when the move dialog opens their collection', async () => {
    const MOCKUPS = hubNode({ id: 'folder-mockups', name: 'Mockups', nodeType: 'folder', parentId: 'folder-designs' });
    withCollections([ENGINEERING]);
    api.hub.getNodeChildren.mockImplementation(
      hubChildrenFake(() => ({ 'kb-eng': [DESIGNS, SPECS_DIR], 'folder-designs': [MOCKUPS] })),
    );
    api.hub.loadFolderData.mockResolvedValue(engineeringContents([DESIGNS, SPECS_DIR, SPEC]));
    openWithSidebarAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
    await screen.findByRole('row', { name: 'spec.pdf' });
    await waitFor(() => expect(childIdsOf('kb-eng')).toEqual(['folder-designs', 'folder-specs']));
    await act(async () => {
      fireEvent.click(sidebarChevron('Designs'));
    });
    await waitFor(() => expect(childIdsOf('folder-designs')).toEqual(['folder-mockups']));

    await chooseRowAction('spec.pdf', 'Move');
    await act(async () => {
      fireEvent.click(await screen.findByRole('button', { name: 'Open Engineering in the move dialog' }));
    });

    await waitFor(() => expect(childIdsOf('kb-eng')).toEqual(['folder-designs', 'folder-specs']));
    expect(childIdsOf('folder-designs')).toEqual(['folder-mockups']);
    expect(within(sidebar).getByText('Mockups')).toBeTruthy();
  });

  it('never shows a folder listing that arrives after sign-out, even once the next user has theirs', async () => {
    useAuthStore.setState({ isAuthenticated: true, accessToken: 'token', user: { id: 'user-a' } });
    let releaseOld: (value: unknown) => void = () => {};
    withCollections([ENGINEERING]);
    api.hub.getNodeChildren.mockImplementation(hubChildrenFake(() => ({})));
    api.hub.loadFolderData.mockImplementationOnce(() => new Promise((resolve) => { releaseOld = resolve; }));
    openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
    await waitFor(() => expect(api.hub.loadFolderData).toHaveBeenCalledTimes(1));

    // The page goes away with sign-out; its request is still in flight.
    cleanup();
    act(() => useAuthStore.getState().logout());
    await act(async () => {
      releaseOld(engineeringContents([SPEC]));
    });
    expect(useKnowledgeBaseStore.getState().tableData).toBeNull();

    let releaseOldAgain: (value: unknown) => void = () => {};
    act(() => useAuthStore.setState({ isAuthenticated: true, accessToken: 'token', user: { id: 'user-a' } }));
    const callsBefore = api.hub.loadFolderData.mock.calls.length;
    api.hub.loadFolderData.mockImplementationOnce(() => new Promise((resolve) => { releaseOldAgain = resolve; }));
    openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
    await waitFor(() => expect(api.hub.loadFolderData.mock.calls.length).toBeGreaterThan(callsBefore));
    cleanup();
    act(() => useAuthStore.getState().logout());
    act(() => useAuthStore.setState({ isAuthenticated: true, accessToken: 'token', user: { id: 'user-b' } }));
    api.hub.loadFolderData.mockResolvedValue(engineeringContents([NOTES]));
    openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
    await screen.findByRole('row', { name: 'notes.txt' });

    await act(async () => {
      releaseOldAgain(engineeringContents([SPEC]));
    });

    expect(useKnowledgeBaseStore.getState().tableData?.items.map((i) => i.id)).toEqual(['rec-notes']);
    expect(screen.queryByRole('row', { name: 'spec.pdf' })).toBeNull();
    act(() => useAuthStore.getState().logout());
  });

  it('expands a collection from its chevron at the collections root', async () => {
    withCollections([ENGINEERING]);
    api.hub.getNodeChildren.mockImplementation(hubChildrenFake(() => ({ 'kb-eng': [DESIGNS, SPECS_DIR] })));
    openWithSidebarAt('/knowledge-base');
    await screen.findByRole('row', { name: 'Engineering' });

    await act(async () => {
      fireEvent.click(sidebarChevron('Engineering'));
    });

    await waitFor(() => expect(within(sidebar).getByText('Designs')).toBeTruthy());
    expect(childIdsOf('kb-eng')).toEqual(['folder-designs', 'folder-specs']);
  });

  it('reloads a folder paged in the sidebar by name, page by page, and keeps its cursor', async () => {
    const drafts = Array.from({ length: 45 }, (_, i) =>
      hubNode({ id: `draft-${i}`, name: `Draft ${String(i).padStart(2, '0')}`, nodeType: 'folder', parentId: 'folder-designs', updatedAt: 45 - i }),
    );
    let renamed = false;
    withCollections([ENGINEERING]);
    api.hub.getNodeChildren.mockImplementation(
      hubChildrenFake(() => ({
        'kb-eng': [DESIGNS, SPECS_DIR],
        'folder-designs': drafts.map((d) => (renamed && d.id === 'draft-3' ? { ...d, name: 'Draft 03 final' } : d)),
      })),
    );
    api.kb.renameNode.mockImplementation(async () => {
      renamed = true;
      return {};
    });
    openEngineeringWithSidebar();
    await waitFor(() => expect(childIdsOf('kb-eng')).toEqual(['folder-designs', 'folder-specs']));
    await act(async () => {
      fireEvent.click(sidebarChevron('Designs'));
    });
    await waitFor(() => expect(childIdsOf('folder-designs')).toHaveLength(20));
    await act(async () => {
      await loadMoreNodeChildrenPage('folder-designs');
    });
    expect(childIdsOf('folder-designs')).toHaveLength(40);
    api.hub.getNodeChildren.mockClear();

    await renameInSidebar('Draft 03', 'Draft 03 final');

    await waitFor(() => expect(within(sidebar).getByText('Draft 03 final')).toBeTruthy());
    const reloads = api.hub.getNodeChildren.mock.calls.filter(([, id]) => id === 'folder-designs');
    expect(reloads.map(([, , params]) => [params.page, params.limit, params.sortBy])).toEqual([
      [1, 20, 'name'],
      [2, 20, 'name'],
    ]);
    expect(childIdsOf('folder-designs')).toHaveLength(40);
    expect(useKnowledgeBaseStore.getState().nodeChildrenPagination.get('folder-designs')).toEqual(
      expect.objectContaining({ hasNext: true, nextCursor: 'p3' }),
    );
  });

  it('shows the new name of a folder renamed inside an open folder while the page shows the collection', async () => {
    const MOCKUPS = hubNode({ id: 'folder-mockups', name: 'Mockups', nodeType: 'folder', parentId: 'folder-designs' });
    let renamed = false;
    withCollections([ENGINEERING]);
    api.hub.getNodeChildren.mockImplementation(async (_type: string, id: string) =>
      hubResponse(
        id === 'kb-eng'
          ? [DESIGNS, SPECS_DIR]
          : id === 'folder-designs'
            ? [renamed ? { ...MOCKUPS, name: 'Wireframes' } : MOCKUPS]
            : [],
      ),
    );
    api.kb.renameNode.mockImplementation(async () => {
      renamed = true;
      return {};
    });
    openEngineeringWithSidebar();
    await waitFor(() => expect(childIdsOf('kb-eng')).toEqual(['folder-designs', 'folder-specs']));
    await act(async () => {
      fireEvent.click(sidebarChevron('Designs'));
    });
    await waitFor(() => expect(within(sidebar).getByText('Mockups')).toBeTruthy());

    await renameInSidebar('Mockups', 'Wireframes');

    await waitFor(() => expect(api.kb.renameNode).toHaveBeenCalled());
    await waitFor(() => expect(within(sidebar).queryByText('Mockups')).toBeNull());
    expect(within(sidebar).getByText('Wireframes')).toBeTruthy();
  });

  it('shows a folder renamed from the sidebar under its open collection, with its new name', async () => {
    const renamedSpecs = { ...SPECS_DIR, name: 'Specifications' };
    let renamed = false;
    withCollections([ENGINEERING]);
    api.hub.getNodeChildren.mockImplementation(async (_type: string, id: string) =>
      hubResponse(id === 'kb-eng' ? [DESIGNS, renamed ? renamedSpecs : SPECS_DIR] : []),
    );
    api.hub.loadFolderData.mockResolvedValue(engineeringContents([DESIGNS, SPECS_DIR]));
    api.kb.renameNode.mockImplementation(async () => {
      renamed = true;
      return {};
    });
    nav.current!.reset('/knowledge-base?nodeType=app&nodeId=kb-eng');
    const view = renderInTheme(
      <>
        <div data-testid="sidebar-slot">
          <KnowledgeBaseSidebarSlot />
        </div>
        <KnowledgeBasePage />
      </>,
    );
    sidebar = within(view.container).getByTestId('sidebar-slot');
    await waitFor(() => expect(childIdsOf('kb-eng')).toEqual(['folder-designs', 'folder-specs']));

    await renameInSidebar('Specs', 'Specifications');

    await waitFor(() => expect(api.kb.renameNode).toHaveBeenCalled());
    await waitFor(() => expect(childIdsOf('kb-eng')).toEqual(['folder-designs', 'folder-specs']));
    expect(within(sidebar).getByText('Specifications')).toBeTruthy();
  });

  it.each([
    { sharing: 'private', engineering: ENGINEERING, other: collection('kb-other', 'Other', { sharingStatus: 'shared' }) },
    { sharing: 'shared', engineering: collection('kb-eng', 'Engineering', { sharingStatus: 'shared' }), other: collection('kb-other', 'Other') },
  ])('opens folders at any depth before and after "load more" ($sharing collection)', async ({ engineering, other }) => {
    // Both sections have a collection on the first page, so the sidebar leaves the second page to "load more".
    api.hub.getNavigationNodes.mockImplementation(async ({ page }: { page?: number }) =>
      (page ?? 1) === 1
        ? hubResponse([engineering, other], {
            pagination: { page: 1, limit: 20, totalItems: 21, totalPages: 2, hasNext: true, hasPrev: false },
          })
        : hubResponse([SALES], {
            pagination: { page: 2, limit: 20, totalItems: 21, totalPages: 2, hasNext: false, hasPrev: true },
          }),
    );
    const children: Record<string, typeof DESIGNS[]> = {
      'kb-eng': [DESIGNS, SPECS_DIR],
      'folder-designs': [MOCKUPS],
      'folder-specs': [DRAFTS],
    };
    api.hub.getNodeChildren.mockImplementation(async (_type: string, id: string) => hubResponse(children[id] ?? []));
    api.hub.loadFolderData.mockResolvedValue(engineeringContents([DESIGNS, SPECS_DIR]));
    nav.current!.reset('/knowledge-base?nodeType=app&nodeId=kb-eng');
    const view = renderInTheme(
      <>
        <div data-testid="sidebar-slot">
          <KnowledgeBaseSidebarSlot />
        </div>
        <KnowledgeBasePage />
      </>,
    );
    sidebar = within(view.container).getByTestId('sidebar-slot');
    await screen.findByRole('row', { name: 'Designs' });
    await waitFor(() => expect(childIdsOf('kb-eng')).toEqual(['folder-designs', 'folder-specs']));
    await waitFor(() => expect(useKnowledgeBaseStore.getState().appRootListPagination).toEqual({ hasNext: true, nextCursor: 'p2' }));

    await act(async () => {
      fireEvent.click(sidebarChevron('Designs'));
    });
    await waitFor(() => expect(childIdsOf('folder-designs')).toEqual(['folder-mockups']));

    await act(async () => {
      await loadMoreRootAppList();
    });
    expect(sidebarIds().sort()).toEqual(['kb-eng', 'kb-other', 'kb-sales']);
    expect(childIdsOf('folder-designs')).toEqual(['folder-mockups']);
    expect(within(sidebar).getByText('Mockups')).toBeTruthy();
    expect(useKnowledgeBaseStore.getState().nodes.map((n) => n.id)).toContain('folder-designs');

    await act(async () => {
      fireEvent.click(sidebarChevron('Specs'));
    });
    await waitFor(() => expect(childIdsOf('folder-specs')).toEqual(['folder-drafts']));
    expect(within(sidebar).getByText('Drafts')).toBeTruthy();
  });
});

describe('Knowledge base page — asking from the chat box', () => {
  function ask(question: string) {
    typeInto(screen.getByPlaceholderText(/Ask/), question);
    fireEvent.keyDown(screen.getByPlaceholderText(/Ask/), { key: 'Enter' });
  }

  function rootPages(itemsByPage: KnowledgeHubNode[][]) {
    api.hub.getNavigationNodes.mockImplementation(async ({ page = 1 }: { page?: number }) =>
      hubResponse(itemsByPage[page - 1] ?? [], {
        pagination: {
          page,
          limit: 200,
          totalItems: 0,
          totalPages: itemsByPage.length,
          hasNext: page < itemsByPage.length,
          hasPrev: page > 1,
        },
      }),
    );
  }

  it('scopes a question at the Collections root to every collection, on every page', async () => {
    const DRIVE_APP = hubNode({ id: 'app-drive', name: 'Drive', nodeType: 'app', origin: 'CONNECTOR', connector: 'DRIVE' });
    rootPages([[ENGINEERING, DRIVE_APP], [SALES]]);
    openAt('/knowledge-base');
    await screen.findByRole('row', { name: 'Engineering' });

    ask('what is in these collections?');

    await waitFor(() => expect(router.push).toHaveBeenCalledWith('/chat'));
    expect(usePendingChatStore.getState().pending?.pageContext.selectedNodes).toEqual([
      { id: 'kb-eng', name: 'Engineering', nodeType: 'app', connector: 'KB' },
      { id: 'kb-sales', name: 'Sales', nodeType: 'app', connector: 'KB' },
    ]);
  });

  it('says so, and sends nothing, when there are more collections than chat can take', async () => {
    const many = Array.from({ length: 201 }, (_, i) => collection(`kb-${i}`, `Collection ${i}`));
    rootPages([many.slice(0, 120), many.slice(120)]);
    openAt('/knowledge-base');
    await screen.findByRole('row', { name: 'Collection 0' });

    ask('what is in these collections?');

    await waitFor(() => expect(toastTexts().some((text) => text.includes('up to 200 collections'))).toBe(true));
    expect(router.push).not.toHaveBeenCalledWith('/chat');
    expect(usePendingChatStore.getState().pending).toBeNull();
    // The refused question stays in the box for another try.
    expect((screen.getByPlaceholderText(/Ask/) as HTMLTextAreaElement).value).toBe('what is in these collections?');
  });

  it('says there is nothing to ask about, and keeps the question, when there are no collections', async () => {
    rootPages([[]]);
    openAt('/knowledge-base');
    await screen.findByPlaceholderText(/Ask/);

    ask('what is in these collections?');

    await waitFor(() => expect(toastTexts().some((text) => text.includes('no collections'))).toBe(true));
    expect(router.push).not.toHaveBeenCalledWith('/chat');
    expect((screen.getByPlaceholderText(/Ask/) as HTMLTextAreaElement).value).toBe('what is in these collections?');
  });

  it("gives the chat chip a connector app's connector when asking from inside it", async () => {
    withCollections();
    api.hub.loadFolderData.mockResolvedValue(
      folderResponse(
        { id: 'app-conf', name: 'QA Confluence', nodeType: 'app', subType: 'Confluence' } as never,
        [{ id: 'app-conf', name: 'QA Confluence', nodeType: 'app' }],
        [hubNode({ id: 'rec-page', name: 'Page', origin: 'CONNECTOR', connector: 'CONFLUENCE', parentId: 'app-conf' })],
      ),
    );
    openAt('/knowledge-base?view=all-records&nodeType=app&nodeId=app-conf');
    await screen.findByRole('row', { name: 'Page' });

    ask('what is here?');

    expect(router.push).toHaveBeenCalledWith('/chat');
    expect(usePendingChatStore.getState().pending?.pageContext.selectedNodes).toEqual([
      { id: 'app-conf', name: 'QA Confluence', nodeType: 'app', connector: 'Confluence' },
    ]);
  });
});

describe('Knowledge base page — the records list is an accessible table', () => {
  // jsdom computes no colours, and the page is mounted without the app's landmarks.
  const AXE_OPTIONS: axe.RunOptions = { rules: { 'color-contrast': { enabled: false }, region: { enabled: false } } };

  async function violations() {
    const result = await axe.run(document.body, AXE_OPTIONS);
    return result.violations.map((v) => ({ rule: v.id, nodes: v.nodes.map((n) => n.target.join(' ')) }));
  }

  it('has no axe violations in All Records', async () => {
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(
      hubResponse([hubNode({ id: 'rec-drive', name: 'Budget.xlsx', origin: 'CONNECTOR', connector: 'GOOGLE_DRIVE', indexingStatus: 'COMPLETED' })]),
    );
    openAt('/knowledge-base?view=all-records');
    await screen.findByRole('row', { name: 'Budget.xlsx' });

    expect(await violations()).toEqual([]);
  });

  it('has no axe violations in a collection', async () => {
    await openEngineering();

    expect(await violations()).toEqual([]);
  });

  it('announces loading outside the table and has no axe violations while rows load', async () => {
    withCollections();
    api.hub.getAllRootItems.mockReturnValue(new Promise(() => {}));
    openAt('/knowledge-base?view=all-records');

    const status = await screen.findByRole('status');
    expect(screen.getByRole('table').contains(status)).toBe(false);
    expect(await violations()).toEqual([]);
  });
});

describe('Knowledge base page — an edition\'s extra listing parameters', () => {
  const ROW = hubNode({ id: 'rec-1', name: 'Plan.docx', origin: 'CONNECTOR', connector: 'GOOGLE_DRIVE' });
  const ON = { keys: ['groupIds', 'groupMode'], known: true };
  const ID = '11111111-1111-4111-8111-111111111111';
  const lastParams = () => api.hub.getAllRootItems.mock.calls.at(-1)?.[0] as Record<string, unknown> | undefined;
  const urlNow = () => nav.current!.getParams().toString();

  it('sends them with the listing when in use, and keeps them in the URL', async () => {
    extraEdition.set(ON);
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([ROW]));
    openAt(`/knowledge-base?view=all-records&groupIds=${ID}&groupMode=direct`);

    expect(await screen.findByRole('row', { name: 'Plan.docx' })).toBeTruthy();
    expect(lastParams()).toMatchObject({ groupIds: ID, groupMode: 'direct' });
    expect(urlNow()).toContain(`groupIds=${ID}`);
  });

  it('holds the listing while it is unknown whether they are in use, and keeps the link intact', async () => {
    extraEdition.set({ keys: ['groupIds', 'groupMode'], known: false });
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([ROW]));
    openAt(`/knowledge-base?view=all-records&groupIds=${ID}`);

    await new Promise((resolve) => setTimeout(resolve, 150));
    expect(api.hub.getAllRootItems).not.toHaveBeenCalled();
    expect(urlNow()).toContain(`groupIds=${ID}`);

    act(() => extraEdition.set(ON));
    expect(await screen.findByRole('row', { name: 'Plan.docx' })).toBeTruthy();
    expect(lastParams()).toMatchObject({ groupIds: ID });
    expect(urlNow()).toContain(`groupIds=${ID}`);
  });

  it('drops them from the filter and the URL once it is known they are not in use, and asks without them', async () => {
    extraEdition.set({ keys: ['groupIds', 'groupMode'], known: false });
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([ROW]));
    openAt(`/knowledge-base?view=all-records&groupIds=${ID}`);
    await new Promise((resolve) => setTimeout(resolve, 100));

    act(() => extraEdition.set({ keys: [], known: true }));
    expect(await screen.findByRole('row', { name: 'Plan.docx' })).toBeTruthy();
    expect(lastParams()).not.toHaveProperty('groupIds');
    await waitFor(() => expect(urlNow()).not.toContain('groupIds'));
    expect(useKnowledgeBaseStore.getState().allRecordsFilter.extra).toBeUndefined();
  });

  it('a registered name that is also a listing parameter never reaches it from the URL', async () => {
    extraEdition.set(ON);
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([ROW]));
    openAt(`/knowledge-base?view=all-records&groupIds=${ID}&include=secret&limit=7`);
    expect(await screen.findByRole('row', { name: 'Plan.docx' })).toBeTruthy();
    expect(lastParams()).toMatchObject({ limit: 7, include: 'counts,permissions,breadcrumbs,availableFilters' });
  });

  it('says what the edition says for a refused listing, and does not ask again by itself', async () => {
    extraEdition.set(ON);
    extraEdition.interpret = ({ error }) => (error ? { action: 'show', message: 'Edition says not available', retryable: false } : null);
    withCollections();
    vi.spyOn(console, 'error').mockImplementation(() => {});
    api.hub.getAllRootItems.mockRejectedValue({ type: 'VALIDATION_ERROR', message: 'Invalid group filter', statusCode: 400 });
    openAt(`/knowledge-base?view=all-records&groupIds=${ID}`);

    expect(await screen.findByText('Edition says not available')).toBeTruthy();
    expect(screen.queryByText('Failed to load records')).toBeNull();
    expect(screen.queryByRole('button', { name: /Try again/i })).toBeNull();
  });

  it('does not count a busy answer down and retry by itself; Retry is the person\'s', async () => {
    extraEdition.set(ON);
    extraEdition.interpret = ({ error }) => (error ? { action: 'show', message: 'Busy, try again', retryable: true } : null);
    withCollections();
    vi.spyOn(console, 'error').mockImplementation(() => {});
    api.hub.getAllRootItems.mockRejectedValue({ type: 'SERVICE_UNAVAILABLE', message: 'busy', statusCode: 503 });
    openAt(`/knowledge-base?view=all-records&groupIds=${ID}`);

    expect(await screen.findByText('Busy, try again')).toBeTruthy();
    const asked = api.hub.getAllRootItems.mock.calls.length;
    await new Promise((resolve) => setTimeout(resolve, 1500));
    expect(api.hub.getAllRootItems).toHaveBeenCalledTimes(asked);
    fireEvent.click(screen.getByRole('button', { name: /Try again|Retry/i }));
    await waitFor(() => expect(api.hub.getAllRootItems).toHaveBeenCalledTimes(asked + 1));
  });

  it('restarts at page 1, filters kept, with the edition\'s notice, when the cursor is refused', async () => {
    extraEdition.set(ON);
    extraEdition.interpret = ({ error }) => (error ? { action: 'restart', message: 'Showing it again from the start' } : null);
    withCollections();
    api.hub.getAllRootItems.mockImplementation(async (params?: { cursor?: string }) => {
      if (params?.cursor) throw { type: 'VALIDATION_ERROR', message: 'Invalid cursor: expired', statusCode: 400 };
      return hubResponse([ROW]);
    });
    openAt(`/knowledge-base?view=all-records&groupIds=${ID}&cursor=old`);

    expect(await screen.findByRole('row', { name: 'Plan.docx' })).toBeTruthy();
    expect(lastParams()).toMatchObject({ groupIds: ID });
    expect(lastParams()).not.toHaveProperty('cursor');
    await waitFor(() => expect(toastTexts()).toContain('Showing it again from the start'));
  });

  it('shows the edition\'s notice when the answer says the listing started over', async () => {
    extraEdition.set(ON);
    extraEdition.interpret = ({ data }) =>
      (data as { listingRestarted?: boolean } | undefined)?.listingRestarted ? { action: 'restart', message: 'Started over' } : null;
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue({ ...hubResponse([ROW]), listingRestarted: true });
    openAt(`/knowledge-base?view=all-records&groupIds=${ID}`);

    expect(await screen.findByRole('row', { name: 'Plan.docx' })).toBeTruthy();
    await waitFor(() => expect(toastTexts()).toContain('Started over'));
  });

  it('F-1: a failed read never deletes the link or the filter: the listing waits, says so, and goes out once it can be read', async () => {
    const UNREADABLE = { keys: ['groupIds', 'groupMode'], known: false, unreadable: true };
    extraEdition.set(UNREADABLE);
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([ROW]));
    openAt(`/knowledge-base?view=all-records&groupIds=${ID}&groupMode=direct`);

    expect(await screen.findByText(/could not be checked yet/)).toBeTruthy();
    expect(api.hub.getAllRootItems).not.toHaveBeenCalled();
    expect(urlNow()).toContain(`groupIds=${ID}`);
    expect(useKnowledgeBaseStore.getState().allRecordsFilter.extra).toEqual({ groupIds: ID, groupMode: 'direct' });

    act(() => extraEdition.set(ON));
    expect(await screen.findByRole('row', { name: 'Plan.docx' })).toBeTruthy();
    expect(lastParams()).toMatchObject({ groupIds: ID, groupMode: 'direct' });
  });

  it('F-1: a read that fails in the middle of the session (a refresh of the flags) keeps the URL and the filter', async () => {
    extraEdition.set(ON);
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([ROW]));
    openAt(`/knowledge-base?view=all-records&groupIds=${ID}`);
    expect(await screen.findByRole('row', { name: 'Plan.docx' })).toBeTruthy();

    act(() => extraEdition.set({ keys: ['groupIds', 'groupMode'], known: false, unreadable: true }));
    await new Promise((resolve) => setTimeout(resolve, 150));
    expect(urlNow()).toContain(`groupIds=${ID}`);
    expect(useKnowledgeBaseStore.getState().allRecordsFilter.extra).toEqual({ groupIds: ID });
  });

  it('F-1: only an answer that says they are not in use (known) drops them; unknown keeps them', async () => {
    extraEdition.set({ keys: ['groupIds'], known: false });
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([ROW]));
    openAt(`/knowledge-base?view=all-records&groupIds=${ID}`);
    await new Promise((resolve) => setTimeout(resolve, 200));
    expect(useKnowledgeBaseStore.getState().allRecordsFilter.extra).toEqual({ groupIds: ID });
    act(() => extraEdition.set({ keys: [], known: true }));
    await waitFor(() => expect(useKnowledgeBaseStore.getState().allRecordsFilter.extra).toBeUndefined());
  });

  it('keeps a link\'s extras while the edition has not said which names it uses, and reads the link again when it does', async () => {
    // No name is registered yet (the edition's flags are still loading): the value is neither dropped from the filter nor rewritten out of the link, and nothing is asked unfiltered.
    extraEdition.set({ keys: [], known: false });
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([ROW]));
    openAt(`/knowledge-base?view=all-records&groupIds=${ID}`);

    await new Promise((resolve) => setTimeout(resolve, 200));
    expect(api.hub.getAllRootItems).not.toHaveBeenCalled();
    expect(urlNow()).toContain(`groupIds=${ID}`);
    expect(useKnowledgeBaseStore.getState().allRecordsFilter.extra).toEqual({ groupIds: ID });

    act(() => extraEdition.set(ON));
    expect(await screen.findByRole('row', { name: 'Plan.docx' })).toBeTruthy();
    expect(lastParams()).toMatchObject({ groupIds: ID });
    expect(urlNow()).toContain(`groupIds=${ID}`);
  });

  it('reading the link again once the names are known leaves the search the reader has typed since', async () => {
    extraEdition.set({ keys: [], known: false });
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([ROW]));
    openAt(`/knowledge-base?view=all-records&groupIds=${ID}`);
    await new Promise((resolve) => setTimeout(resolve, 100));

    // Typed, and not yet in the link (the link follows after the debounce).
    act(() => useKnowledgeBaseStore.getState().setAllRecordsSearchQuery('budget'));
    act(() => extraEdition.set(ON));

    await waitFor(() => expect(lastParams()).toMatchObject({ groupIds: ID }));
    expect(useKnowledgeBaseStore.getState().allRecordsSearchQuery).toBe('budget');
    expect(useKnowledgeBaseStore.getState().allRecordsFilter.extra).toEqual({ groupIds: ID });
  });

  it('applies the edition\'s rules for the values to a link read before the names were known', async () => {
    extraEdition.set({ keys: [], known: false });
    extraEdition.normalize = (bag) => (bag?.groupIds ? { ...bag, groupIds: bag.groupIds.split(',').slice(0, 2).join(',') } : bag);
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([ROW]));
    openAt('/knowledge-base?view=all-records&groupIds=a1,a2,a3');
    await new Promise((resolve) => setTimeout(resolve, 150));
    expect(useKnowledgeBaseStore.getState().allRecordsFilter.extra).toEqual({ groupIds: 'a1,a2,a3' });

    act(() => extraEdition.set(ON));
    expect(await screen.findByRole('row', { name: 'Plan.docx' })).toBeTruthy();
    expect(lastParams()).toMatchObject({ groupIds: 'a1,a2' });
    expect(urlNow()).not.toContain('a3');
  });

  it('ends the request still out for the earlier extras when a new one is held until the names are known', async () => {
    extraEdition.set(ON);
    withCollections();
    const out: { resolve: (value: unknown) => void; signal?: AbortSignal; params: Record<string, unknown> }[] = [];
    api.hub.getAllRootItems.mockImplementation(
      (params: Record<string, unknown>, options?: { signal?: AbortSignal }) =>
        new Promise((resolve) => {
          out.push({ resolve, signal: options?.signal, params });
        }),
    );
    openAt(`/knowledge-base?view=all-records&groupIds=${ID}`);
    await waitFor(() => expect(out.length).toBeGreaterThan(0));
    const sent = out.length;
    const earlier = out[sent - 1];

    act(() => extraEdition.set({ keys: ['groupIds', 'groupMode'], known: false }));
    act(() => useKnowledgeBaseStore.getState().setAllRecordsFilter({ extra: { groupIds: 'other-value' } }));
    await waitFor(() => expect(earlier.signal?.aborted).toBe(true));
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(out).toHaveLength(sent);                                          // the replacement is held

    await act(async () => earlier.resolve(hubResponse([hubNode({ id: 'stale', name: 'Stale.docx', origin: 'CONNECTOR', connector: 'GOOGLE_DRIVE' })])));
    expect(screen.queryByRole('row', { name: 'Stale.docx' })).toBeNull();

    act(() => extraEdition.set(ON));
    await waitFor(() => expect(out.length).toBeGreaterThan(sent));
    const last = out[out.length - 1];
    expect(last.params).toMatchObject({ groupIds: 'other-value' });
    await act(async () => last.resolve(hubResponse([ROW])));
    expect(await screen.findByRole('row', { name: 'Plan.docx' })).toBeTruthy();
  });

  it('R2-B: the edition\'s normalizing is wired in: a link of 6 ids is asked for with 5', async () => {
    extraEdition.set(ON);
    extraEdition.normalize = (bag) => (bag?.groupIds ? { ...bag, groupIds: bag.groupIds.split(',').slice(0, 5).join(',') } : bag);
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([ROW]));
    const six = ['a1', 'a2', 'a3', 'a4', 'a5', 'a6'].join(',');
    openAt(`/knowledge-base?view=all-records&groupIds=${six}`);
    expect(await screen.findByRole('row', { name: 'Plan.docx' })).toBeTruthy();
    expect(lastParams()).toMatchObject({ groupIds: 'a1,a2,a3,a4,a5' });
    expect(urlNow()).not.toContain('a6');
  });

  it('F-2: an applied extra counts as an active filter: an empty answer says "No results found", not "No records found"', async () => {
    extraEdition.set(ON);
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([]));
    openAt(`/knowledge-base?view=all-records&groupIds=${ID}`);
    expect(await screen.findByText('No results found')).toBeTruthy();
    expect(screen.queryByText('No records found')).toBeNull();
  });

  it('F-2: changing an extra asks for the listing again with the new value (the refetch key)', async () => {
    extraEdition.set(ON);
    withCollections();
    api.hub.getAllRootItems.mockResolvedValue(hubResponse([ROW]));
    openAt(`/knowledge-base?view=all-records&groupIds=${ID}`);
    expect(await screen.findByRole('row', { name: 'Plan.docx' })).toBeTruthy();
    const before = api.hub.getAllRootItems.mock.calls.length;
    act(() => useKnowledgeBaseStore.getState().setAllRecordsFilter({ extra: { groupIds: 'other-value' } }));
    await waitFor(() => expect(api.hub.getAllRootItems.mock.calls.length).toBeGreaterThan(before));
    expect(lastParams()).toMatchObject({ groupIds: 'other-value' });
  });
});
