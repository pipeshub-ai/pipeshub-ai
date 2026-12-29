import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { useUploadStore, type UploadItem } from '@/lib/store/upload-store';
import { UploadProgressTracker } from '../upload-progress-tracker';

const item = (id: string, status: UploadItem['status']) => ({ id, name: `${id}.pdf`, size: 10, status, type: 'file', uploadId: 'u1' }) as UploadItem;

function show(items: UploadItem[]) {
  useUploadStore.setState({
    items,
    isVisible: true,
    isCollapsed: false,
    totalCount: items.length,
    completedCount: items.filter((i) => i.status === 'completed').length,
  });
  render(<Theme><UploadProgressTracker /></Theme>);
}

afterEach(cleanup);

describe('the upload tracker', () => {
  it('counts files that are done or failed as progress while others still upload', () => {
    show([item('a', 'completed'), item('b', 'failed'), item('c', 'uploading'), item('d', 'pending')]);
    const bar = screen.getByRole('progressbar');
    expect(bar.getAttribute('aria-valuenow')).toBe('2');
    expect((bar.firstElementChild as HTMLElement).style.transform).toBe('translateX(-50%)');
    expect(screen.getAllByTestId('upload-item-row').map((row) => row.dataset.status)).toEqual(['failed', 'uploading', 'pending', 'completed']);
  });

  it('puts the bar away when nothing is uploading any more', () => {
    show([item('a', 'completed'), item('b', 'failed')]);
    expect(screen.queryByRole('progressbar')).toBeNull();
  });
});
