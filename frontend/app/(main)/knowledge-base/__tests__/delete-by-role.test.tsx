/**
 * Who is offered Delete, by collection role, in every menu that has one: Can edit (WRITER)
 * deletes files and folders like an owner, Can view (READER) deletes nothing, and only an
 * owner deletes the collection itself. Rows carry the permission the listing sends for the
 * role (canEdit and canDelete for OWNER and WRITER).
 */
import React from 'react';
import { act } from 'react';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { cleanup, screen, within } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { KbGridView } from '../components/kb-grid-view';
import { KbListView } from '../components/kb-list-view';
import { FolderTreeItem } from '../sidebar/section-element/folder-tree-item';
import type { KnowledgeHubNode, NodePermission } from '../types';
import { canDeleteKbTableItem } from '../utils/kb-table-item-actions';
import { hubNode, installBrowserShims, openRowMenu, renderInTheme } from './kb-page-harness';

// Group permissions grant everything: this is about the collection role.
vi.mock('../hooks/use-collection-group-permissions', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../hooks/use-collection-group-permissions')>()),
  useCollectionGroupPermissions: () => ({ canEdit: true, canDelete: true, canManageSync: true }),
}));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));
// No hover needed for the sidebar's "…" button to render.
vi.mock('@/lib/hooks/use-can-hover', () => ({ useCanHover: () => false }));

beforeAll(installBrowserShims);
afterEach(cleanup);

type Role = 'OWNER' | 'WRITER' | 'READER';
type Kind = 'record' | 'folder' | 'app';

const permissionFor = (role: Role): NodePermission => {
  const writes = role === 'OWNER' || role === 'WRITER';
  return { role, canEdit: writes, canDelete: writes };
};

const NAMES: Record<Kind, string> = { record: 'Runbook.pdf', folder: 'Docs', app: 'Team notes' };

const node = (kind: Kind, role: Role) =>
  hubNode({
    id: `${kind}-1`,
    name: NAMES[kind],
    nodeType: kind,
    connector: 'KB',
    connectorId: 'kb-1',
    hasChildren: kind !== 'record',
    permission: permissionFor(role),
  });

const handlers = {
  onRename: vi.fn(async () => {}),
  onMove: vi.fn(),
  onDelete: vi.fn(),
};

const hasDelete = (menu: HTMLElement) =>
  within(menu).queryAllByRole('menuitem').some((item) => item.textContent?.trim().endsWith('Delete'));

async function openMenu(trigger: HTMLElement) {
  await act(async () => {
    trigger.focus();
    trigger.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  });
  return screen.getByRole('menu');
}

async function listOffersDelete(item: KnowledgeHubNode) {
  renderInTheme(
    <KbListView
      items={[item]}
      selectedItems={new Set()}
      allSelected={false}
      sort={{ field: 'name', order: 'asc' }}
      onSelectAll={() => {}}
      onSelectItem={() => {}}
      onItemClick={() => {}}
      onSort={() => {}}
      {...handlers}
    />,
  );
  return hasDelete(await openRowMenu(item.name));
}

async function gridOffersDelete(item: KnowledgeHubNode) {
  renderInTheme(
    <KbGridView items={[item]} selectedItems={new Set()} onSelectItem={() => {}} onItemClick={() => {}} {...handlers} />,
  );
  return hasDelete(await openMenu(screen.getByRole('button', { name: `More options for ${item.name}` })));
}

async function sidebarOffersDelete(item: KnowledgeHubNode) {
  renderInTheme(
    <FolderTreeItem
      node={{ ...item, children: [], isExpanded: false, depth: 0 } as never}
      isSelected={false}
      onSelect={() => {}}
      onToggle={() => {}}
      expandedFolders={{}}
      onRename={async () => {}}
      onDelete={() => {}}
    />,
  );
  // A node with nothing to offer has no "…" button at all.
  const trigger = screen.queryByRole('button', { name: `More options for ${item.name}` });
  return trigger ? hasDelete(await openMenu(trigger)) : false;
}

const MENUS = [
  ['list row', listOffersDelete],
  ['grid card', gridOffersDelete],
  ['sidebar tree', sidebarOffersDelete],
] as const;

const CASES: [Role, Kind, boolean][] = [
  ['OWNER', 'record', true],
  ['OWNER', 'folder', true],
  ['OWNER', 'app', true],
  ['WRITER', 'record', true],
  ['WRITER', 'folder', true],
  ['WRITER', 'app', false],
  ['READER', 'record', false],
  ['READER', 'folder', false],
  ['READER', 'app', false],
];

describe.each(MENUS)('Delete in the %s menu', (_menu, offersDelete) => {
  it.each(CASES)('%s on a %s: %s', async (role, kind, expected) => {
    expect(await offersDelete(node(kind, role))).toBe(expected);
  });
});

describe('Delete in the selection bar', () => {
  // The bar offers Delete only when every ticked row may be deleted (page.tsx bulkDeleteDenied).
  it.each(CASES)('%s on a %s: %s', (role, kind, expected) => {
    expect(canDeleteKbTableItem(node(kind, role))).toBe(expected);
  });
});
