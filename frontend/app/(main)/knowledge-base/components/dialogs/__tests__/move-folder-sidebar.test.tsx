import React from 'react';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { afterEach, describe, expect, it } from 'vitest';
import '@/lib/__tests__/test-i18n';
import { MoveFolderSidebar } from '../move-folder-sidebar';

const tree = { id: 'kb1', name: 'Docs', depth: 0, parentId: null, isExpanded: true, children: [] };
const open = (currentFolderId: string | null) =>
  render(
    <Theme>
      <MoveFolderSidebar
        open
        onOpenChange={() => undefined}
        currentFolderId={currentFolderId}
        collectionTree={tree}
        onMove={() => undefined}
      />
    </Theme>
  );
const moveDisabled = () => screen.getByRole('button', { name: /Move$/ }).hasAttribute('disabled');

describe('MoveFolderSidebar', () => {
  afterEach(cleanup);

  it.each([null, 'kb1'])('does not offer the collection an item is already in (%s)', (id) => {
    open(id);
    expect(screen.getByText('Current')).toBeTruthy();
    fireEvent.click(screen.getByText('Docs'));
    expect(moveDisabled()).toBe(true);
  });

  it('offers the collection when the item is in a folder', () => {
    open('folder1');
    fireEvent.click(screen.getByText('Docs'));
    expect(moveDisabled()).toBe(false);
  });
});
