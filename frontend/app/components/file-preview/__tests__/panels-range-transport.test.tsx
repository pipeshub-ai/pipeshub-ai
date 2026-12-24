/**
 * A PDF read by byte ranges reaches the renderer from every preview surface: the docked panel, fullscreen and the
 * phone layout, and from the chat store's file through `chatPreviewProps`.
 */
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import type { RecordRangeSource } from '@/lib/record-content/pdf-range-transport';

const rendered = vi.hoisted(() => [] as Array<{ rangeSource?: unknown; fileUrl?: string }>);
vi.mock('../renderers/file-preview-renderer', () => ({
  FilePreviewRenderer: (props: { rangeSource?: unknown; fileUrl?: string }) => {
    rendered.push(props);
    return <div data-testid="document" />;
  },
}));
vi.mock('../citations-panel', () => ({ CitationsPanel: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));

import { FilePreviewInlinePanel } from '../file-preview-inline-panel';
import { FilePreviewFullscreen } from '../file-preview-fullscreen';
import { FilePreviewMobile } from '../file-preview-mobile';
import { chatPreviewProps } from '@/app/(main)/chat/preview-props';

const transport = { length: 200, stats: {}, destroy: () => {} } as unknown as RecordRangeSource;
const file = { id: 'r1', name: 'big.pdf', url: '', type: 'application/pdf', rangeSource: transport };
const citations = [{ id: 'c1', content: 'cited', pageNumbers: [3] }];

afterEach(() => {
  cleanup();
  rendered.length = 0;
});

describe('preview surfaces hand a range-read PDF to the renderer', () => {
  it.each([
    ['docked panel', () => <FilePreviewInlinePanel source="chat" file={file} citations={citations} defaultTab="preview" onClose={() => {}} />],
    ['fullscreen', () => <FilePreviewFullscreen source="chat" file={file} citations={citations} onClose={() => {}} />],
    ['phone', () => <FilePreviewMobile source="chat" file={file} citations={citations} open onOpenChange={() => {}} />],
  ])('%s', (_name, surface) => {
    render(<Theme>{surface()}</Theme>);
    expect(rendered.length).toBeGreaterThan(0);
    expect(rendered[rendered.length - 1].rangeSource).toBe(transport);
    expect(rendered[rendered.length - 1].fileUrl).toBe('');
  });

  it('chatPreviewProps carries the transport of the chat store file', () => {
    expect(chatPreviewProps({ ...file }).file.rangeSource).toBe(transport);
  });
});

it('phone: Download and Close grow themselves for fingers, so neither tap area lies over the other', () => {
  const stored = { ...file, blob: new Blob(['x']) };
  render(<Theme><FilePreviewMobile source="chat" file={stored} showDownload open onOpenChange={() => {}} /></Theme>);
  const icon = (name: string) => document.querySelector(`button[title="${name}"]`);
  for (const name of ['Download', 'Close']) {
    expect(icon(name)?.classList.contains('touch-size')).toBe(true);
    expect(icon(name)?.classList.contains('touch-hit')).toBe(false);
  }
});
