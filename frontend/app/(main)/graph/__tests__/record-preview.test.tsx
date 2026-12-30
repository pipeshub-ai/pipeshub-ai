import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { create } from 'zustand';
import { RecordPreview } from '../components/record-preview';

type File = { id: string; name: string; url: string; type: string; rangeSource?: unknown };
const useStore = create<{ previewFile: File | null; previewMode: string; clearPreview: () => void; setPreviewMode: (m: string) => void }>((set) => ({
  previewFile: null,
  previewMode: 'sidebar',
  clearPreview: () => set({ previewFile: null, previewMode: 'sidebar' }),
  setPreviewMode: (previewMode) => set({ previewMode }),
}));
const show = (id: string) => useStore.setState({ previewFile: { id, name: `${id}.pdf`, url: '', type: 'pdf' } });
const open = vi.fn();

vi.mock('@/chat/store', () => ({ useChatStore: Object.assign((s: never) => useStore(s), { getState: () => useStore.getState() }) }));
vi.mock('@/chat/record-preview', () => ({ openRecordPreview: (t: { recordId: string }) => open(t) }));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('@/app/components/file-preview', () => ({
  FilePreviewSidebar: ({ file, open: shown, onOpenChange }: { file: File; open: boolean; onOpenChange: (o: boolean) => void }) =>
    shown ? (
      <button type="button" data-range-read={file.rangeSource ? 'yes' : 'no'} onClick={() => onOpenChange(false)}>
        {file.name}
      </button>
    ) : null,
  FilePreviewFullscreen: () => null,
}));

beforeEach(() => {
  useStore.setState({ previewFile: null, previewMode: 'sidebar' });
  open.mockReset();
});
afterEach(cleanup);

describe('RecordPreview', () => {
  const R1 = { id: 'r1', name: 'Plan.pdf' };

  it('loads the record into the file preview, and drops it when closed', async () => {
    open.mockImplementation(async () => show('r1'));
    const onClose = vi.fn();
    const view = render(<RecordPreview record={R1} onClose={onClose} />);
    await act(async () => {});
    expect(open).toHaveBeenCalledWith({ recordId: 'r1', recordName: 'Plan.pdf' });
    fireEvent.click(screen.getByRole('button', { name: 'r1.pdf' }));
    expect(onClose).toHaveBeenCalled();
    view.rerender(<RecordPreview record={null} onClose={onClose} />);
    expect(useStore.getState().previewFile).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('hands a PDF read by byte ranges to the preview', async () => {
    const rangeSource = { length: 1 };
    open.mockImplementation(async () => useStore.setState({ previewFile: { id: 'r1', name: 'r1.pdf', url: '', type: 'application/pdf', rangeSource } }));
    render(<RecordPreview record={R1} onClose={vi.fn()} />);
    await act(async () => {});
    expect(screen.getByRole('button', { name: 'r1.pdf' }).getAttribute('data-range-read')).toBe('yes');
  });

  it('shows nothing that another page left in the store', () => {
    show('other');
    render(<RecordPreview record={null} onClose={vi.fn()} />);
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('keeps nothing when the load finishes after the page was left', async () => {
    let finish = () => {};
    open.mockImplementation(() => new Promise<void>((resolve) => {
      finish = () => {
        show('r1');
        resolve();
      };
    }));
    const view = render(<RecordPreview record={R1} onClose={vi.fn()} />);
    view.unmount();
    await act(async () => finish());
    expect(useStore.getState().previewFile).toBeNull();
  });
});
