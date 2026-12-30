import React from 'react';
import { describe, it, expect, afterEach, beforeAll, vi } from 'vitest';
import { render, screen, cleanup, fireEvent, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import en from '@/lib/i18n/locales/en-US.json';
import { i18n } from '@/lib/i18n';
const kb = vi.hoisted(() => ({ streamRecord: vi.fn() }));
vi.mock('@/knowledge-base/api', () => ({ KnowledgeBaseApi: kb }));

import { AttachmentChip } from '../attachment-chip';
import { ComposerAttachmentTile } from '../../attachment-tile';
import type { UploadedFile } from '../../../types';
import type { AttachmentRef } from '../../../types';

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});
afterEach(() => cleanup());

const upload = (overrides: Partial<AttachmentRef> = {}): AttachmentRef => ({
  recordId: 'rec-1',
  recordName: 'q3-plan.pdf',
  mimeType: 'application/pdf',
  extension: 'pdf',
  virtualRecordId: 'vr-1',
  ...overrides,
});

const renderChip = (attachment: AttachmentRef, onOpen = vi.fn()) => {
  render(
    <Theme>
      <AttachmentChip attachment={attachment} onOpen={onOpen} />
    </Theme>,
  );
  return onOpen;
};

describe('AttachmentChip: an upload erased with another conversation (QA15G-9, ERA-30)', () => {
  it('reads as removed, names the file, and opens nothing', () => {
    const onOpen = renderChip(upload({ removed: true }));
    const chip = screen.getByTestId('attachment-removed-chip');
    expect(chip.textContent).toContain('q3-plan.pdf');
    expect(chip.textContent).toContain(en.chat.attachments.removed);
    expect(chip.getAttribute('aria-label')).toBe(
      en.chat.attachments.removedTitle.replace('{{name}}', 'q3-plan.pdf'),
    );
    expect(screen.queryByRole('button')).toBeNull();
    fireEvent.click(chip);
    fireEvent.keyDown(chip, { key: 'Enter' });
    expect(onOpen).not.toHaveBeenCalled();
  });

  it('a live upload is a button that opens it, by click or keyboard', () => {
    const onOpen = renderChip(upload());
    expect(screen.queryByTestId('attachment-removed-chip')).toBeNull();
    const chip = screen.getByRole('button', { name: /q3-plan\.pdf/ });
    fireEvent.click(chip);
    fireEvent.keyDown(chip, { key: ' ' });
    expect(onOpen).toHaveBeenCalledTimes(2);
    expect(onOpen).toHaveBeenCalledWith(upload());
  });
});

describe('image attachments show the image, not a name and a size', () => {
  beforeAll(() => {
    URL.createObjectURL = vi.fn(() => 'blob:thumb');
    URL.revokeObjectURL = vi.fn();
  });

  it('a sent image is a thumbnail named for the file that opens the preview; one that cannot be read is a card', async () => {
    kb.streamRecord.mockResolvedValueOnce(new Blob(['x'], { type: 'image/png' }));
    const onOpen = renderChip(upload({ recordId: 'img-1', recordName: 'chart.png', mimeType: 'image/png', extension: 'png' }));
    const thumb = screen.getByRole('button', { name: 'chart.png' });
    await waitFor(() => expect(thumb.querySelector('img')?.getAttribute('src')).toBe('blob:thumb'));
    expect(thumb.textContent).toBe('');
    fireEvent.click(thumb);
    expect(onOpen).toHaveBeenCalledTimes(1);
    cleanup();

    kb.streamRecord.mockRejectedValueOnce(new Error('gone'));
    renderChip(upload({ recordId: 'img-2', recordName: 'lost.png', mimeType: 'image/png', extension: 'png' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'lost.png' }).textContent).toContain('PNG'));
  });

  it('a picked image in the composer shows itself, with no name or size, opens the preview, and removes from its corner', () => {
    const onRemove = vi.fn();
    const onOpen = vi.fn();
    const file: UploadedFile = {
      id: 'f1',
      file: new File(['x'], 'photo.jpg', { type: 'image/jpeg' }),
      name: 'photo.jpg',
      size: 2048,
      type: 'image/jpeg',
      status: 'uploaded',
    };
    render(
      <Theme>
        <ComposerAttachmentTile file={file} onRemove={onRemove} onRetry={vi.fn()} onOpen={onOpen} />
      </Theme>,
    );
    expect(screen.getByRole('img', { name: 'photo.jpg' }).getAttribute('src')).toBe('blob:thumb');
    expect(screen.queryByText('photo.jpg')).toBeNull();
    expect(screen.queryByText('2 KB')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Remove photo.jpg' }));
    expect(onRemove).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: 'photo.jpg' }));
    expect(onOpen).toHaveBeenCalledTimes(1);
  });
});
