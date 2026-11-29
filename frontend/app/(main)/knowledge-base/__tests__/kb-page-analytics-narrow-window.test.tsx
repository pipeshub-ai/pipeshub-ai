import React, { useSyncExternalStore } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, cleanup, fireEvent, screen, within } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { useToastStore } from '@/lib/store/toast-store';
import { useUploadStore } from '@/lib/store/upload-store';
import { usePendingChatStore } from '@/lib/store/pending-chat-store';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { useKnowledgeBaseStore } from '../store';
import { resetKnowledgeBaseSession } from '../utils/sidebar-session';
import KnowledgeBasePage from '../page';
import {
  collection,
  createNavigation,
  folderResponse,
  hubNode,
  hubResponse,
  installBrowserShims,
  renderInTheme,
} from './kb-page-harness';

// Every test here mounts the whole page (some with the sidebar and dozens of
// rows); on a busy machine under coverage they run past Vitest's 5 s default.
vi.setConfig({ testTimeout: 20_000 });

// Window width, so the header folds its secondary actions into "More options" (tablet and phone).
const width = vi.hoisted(() => ({ belowDesktop: false, mobile: false }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({
  useIsMobile: () => width.mobile,
  useIsBelowDesktop: () => width.belowDesktop,
}));

const nav = vi.hoisted(() => ({ current: null as ReturnType<typeof createNavigation> | null }));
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
    file: { name: string; url: string };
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
  api.hub.getNavigationNodes.mockResolvedValue(hubResponse(list));
}

function openAt(url: string) {
  nav.current!.reset(url);
  return renderInTheme(<KnowledgeBasePage />);
}


describe('Analytics in every window width and place', () => {
  const panel = () => useKnowledgeBaseStore.getState().collectionStatsPanel;
  const CONNECTOR = { id: 'conn-1', name: 'my-repo [4eacf7e0e4]', nodeType: 'app', subType: 'Local Repository' };
  const GROUP = hubNode({ id: 'rg-1', name: 'my-repo', nodeType: 'recordGroup', parentId: 'conn-1', origin: 'CONNECTOR', hasChildren: true });
  afterEach(() => { width.belowDesktop = false; width.mobile = false; });

  async function overflowItem(name: RegExp) {
    const trigger = screen.getByRole('button', { name: 'More options' });
    await act(async () => {
      trigger.focus();
      trigger.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    });
    const menu = screen.getByRole('menu');
    return within(menu).queryByRole('menuitem', { name });
  }

  for (const [label, w] of [['tablet', { belowDesktop: true, mobile: false }], ['phone', { belowDesktop: true, mobile: true }]] as const) {
    it(`${label}: at a connector root Analytics is in "More options" and reports on the connector`, async () => {
      Object.assign(width, w);
      withCollections([ENGINEERING, hubNode({ ...CONNECTOR, origin: 'CONNECTOR', connector: 'Local Repository', hasChildren: true })]);
      api.hub.loadFolderData.mockResolvedValue(folderResponse(CONNECTOR, [CONNECTOR], [GROUP]));
      openAt('/knowledge-base?nodeType=app&nodeId=conn-1');
      await screen.findByRole('row', { name: GROUP.name });
      expect(screen.queryByRole('button', { name: /^Analytics$/ })).toBeNull();
      const item = await overflowItem(/Analytics/);
      expect(item).toBeTruthy();
      await act(async () => { fireEvent.click(item!); });
      expect(panel()).toEqual({ open: true, collectionId: 'conn-1', collectionName: CONNECTOR.name });
    });

    it(`${label}: at a private collection root before the sidebar lists it, Analytics is in "More options"`, async () => {
      Object.assign(width, w);
      api.hub.getNavigationNodes.mockImplementation(() => new Promise(() => {}));
      api.hub.loadFolderData.mockResolvedValue(engineeringContents([SPEC]));
      openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
      await screen.findByRole('row', { name: SPEC.name });
      const item = await overflowItem(/Analytics/);
      expect(item).toBeTruthy();
      await act(async () => { fireEvent.click(item!); });
      expect(panel().collectionId).toBe('kb-eng');
    });
  }

  it('in a folder of a collection Analytics reports on the collection, not the folder', async () => {
    withCollections();
    api.hub.loadFolderData.mockResolvedValue(folderResponse(DESIGNS, [...ENGINEERING_TRAIL, { id: DESIGNS.id, name: DESIGNS.name, nodeType: 'folder' }], [NOTES]));
    openAt(`/knowledge-base?nodeType=folder&nodeId=${DESIGNS.id}`);
    await screen.findByRole('row', { name: NOTES.name });
    fireEvent.click(screen.getByRole('button', { name: /Analytics/ }));
    expect(panel()).toEqual({ open: true, collectionId: 'kb-eng', collectionName: 'Engineering' });
  });

  it('a connector opened with no trail yet offers no Analytics for the wrong target', async () => {
    withCollections();
    api.hub.loadFolderData.mockImplementation(() => new Promise(() => {}));
    openAt('/knowledge-base?nodeType=app&nodeId=conn-1');
    await act(async () => {});
    const button = screen.queryByRole('button', { name: /Analytics/ });
    if (button) {
      fireEvent.click(button);
      expect(panel().collectionId).toBe('conn-1');
    }
  });

  it('moving from one connector to the next, Analytics does not report on the one that was left while the next loads', async () => {
    withCollections();
    api.hub.loadFolderData.mockResolvedValue(engineeringContents([SPEC]));
    openAt('/knowledge-base?nodeType=app&nodeId=kb-eng');
    await screen.findByRole('row', { name: SPEC.name });
    expect(screen.getByRole('button', { name: /Analytics/ })).toBeTruthy();
    api.hub.loadFolderData.mockImplementation(() => new Promise(() => {}));
    await act(async () => { nav.current!.setUrl('/knowledge-base?nodeType=app&nodeId=conn-1'); });
    expect(screen.queryByRole('button', { name: /Analytics/ })).toBeNull();
    expect(panel().open).toBe(false);
  });

  it('All Records offers no Analytics', async () => {
    withCollections();
    openAt('/knowledge-base?view=all-records');
    await act(async () => {});
    expect(screen.queryByRole('button', { name: /Analytics/ })).toBeNull();
  });
});
