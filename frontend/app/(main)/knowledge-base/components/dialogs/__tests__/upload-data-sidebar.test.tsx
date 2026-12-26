import React from 'react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

vi.mock('@/lib/hooks/use-upload-limits', () => ({
  useUploadLimits: () => ({ maxFileSizeMB: 30, maxFileSizeBytes: 30 * 1024 * 1024 }),
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/file-icon', () => ({ FileIcon: () => null }));

import { UploadDataSidebar, readDroppedItems } from '../upload-data-sidebar';

vi.stubGlobal(
  'ResizeObserver',
  class {
    observe() {}
    unobserve() {}
    disconnect() {}
  },
);

afterEach(cleanup);

function renderSidebar(onSave: (items: unknown[]) => boolean | void) {
  render(
    <Theme>
      <UploadDataSidebar open onOpenChange={() => {}} onSave={onSave} />
    </Theme>,
  );
}

function pickFile(name: string) {
  const input = screen.getByTestId('upload-input-file') as HTMLInputElement;
  fireEvent.change(input, { target: { files: [new File(['x'], name, { type: 'text/plain' })] } });
}

describe('files dropped on the page', () => {
  const fileEntry = (name: string) => ({
    isFile: true,
    isDirectory: false,
    name,
    file: (done: (f: File) => void) => done(new File(['x'], name)),
  });
  const folderEntry = (name: string, children: unknown[]) => ({
    isFile: false,
    isDirectory: true,
    name,
    createReader: () => {
      const batches = [children, []];
      return { readEntries: (done: (entries: unknown[]) => void) => done(batches.shift() ?? []) };
    },
  });

  it('reads every file and folder, though the browser empties the drop at the first wait', async () => {
    const items = [
      { webkitGetAsEntry: () => folderEntry('Reports', [folderEntry('q1', [fileEntry('one.txt')])]) },
      { webkitGetAsEntry: () => folderEntry('Plans', [fileEntry('two.txt')]) },
      { webkitGetAsEntry: () => fileEntry('readme.txt'), getAsFile: () => new File(['x'], 'readme.txt') },
    ];
    const reading = readDroppedItems({ items } as unknown as DataTransfer);
    items.length = 0;

    const dropped = await reading;
    expect(dropped.map((d) => [d.type, d.name, d.filesWithPaths?.map((f) => f.relativePath)])).toEqual([
      ['file', 'readme.txt', undefined],
      ['folder', 'Reports', ['q1/one.txt']],
      ['folder', 'Plans', ['two.txt']],
    ]);
  });

  it('are in the panel when it opens, and are saved with it', () => {
    const onSave = vi.fn();
    const file = new File(['x'], 'dropped.txt');
    render(
      <Theme>
        <UploadDataSidebar
          open
          onOpenChange={() => {}}
          onSave={onSave}
          droppedItems={[{ id: 'd1', name: file.name, size: 1, type: 'file', file }]}
        />
      </Theme>,
    );
    expect(screen.getByText('dropped.txt')).toBeTruthy();
    fireEvent.click(screen.getByTestId('upload-sidebar-save'));
    expect(onSave.mock.calls[0][0]).toHaveLength(1);
  });
});

describe('UploadDataSidebar — save', () => {
  it('keeps the picked files when the page refuses the upload', async () => {
    const onSave = vi.fn(() => false);
    renderSidebar(onSave);
    pickFile('readme.txt');
    await screen.findByTestId('upload-selected-file-row');

    fireEvent.click(screen.getByTestId('upload-sidebar-save'));

    expect(onSave).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId('upload-selected-file-row')).toBeTruthy();
  });

  it('clears the picked files once the page takes the upload', async () => {
    const onSave = vi.fn(() => true);
    renderSidebar(onSave);
    pickFile('readme.txt');
    await screen.findByTestId('upload-selected-file-row');

    fireEvent.click(screen.getByTestId('upload-sidebar-save'));

    await waitFor(() => expect(screen.queryByTestId('upload-selected-file-row')).toBeNull());
  });
});
