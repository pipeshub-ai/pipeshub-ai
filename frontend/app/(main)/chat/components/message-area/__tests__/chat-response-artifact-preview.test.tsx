import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { ErrorType } from '@/lib/api';
import { useToastStore } from '@/lib/store/toast-store';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';

const kb = vi.hoisted(() => ({ streamRecord: vi.fn(), streamDownloadRecord: vi.fn(), getRecordDetails: vi.fn() }));
vi.mock('@/app/(main)/knowledge-base/api', () => ({ KnowledgeBaseApi: kb }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));
vi.mock('@/app/(main)/workspace/mcp-servers/api', () => ({ McpServersApi: {} }));
vi.mock('../../../streaming', () => ({ streamMessageForSlot: vi.fn() }));
vi.mock('@/app/components/file-preview/renderers/file-preview-renderer', () => ({ FilePreviewRenderer: () => null }));

import { ChatResponse } from '../chat-response';
import { FilePreviewFullscreen, FilePreviewInlinePanel } from '@/app/components/file-preview';
import { FilePreviewMobile } from '@/app/components/file-preview/file-preview-mobile';
import { chatPreviewProps } from '../../../preview-props';
import { useChatStore } from '../../../store';
import { previewJobFile } from '../job-card/preview-job-file';

const EVIL = 'https://evil.example/steal.csv';
const SIGNED = 'https://bucket.s3.amazonaws.com/data.csv?X-Amz-Signature=abc';

function answerWith(url: string, recordId = 'rec-1') {
  return `Done. ::artifact[data.csv](${url}){text/csv|doc-1|${recordId}|DATA_FILE|1}`;
}

function failure(statusCode: number) {
  return { type: ErrorType.SERVER_ERROR, message: 'boom', statusCode };
}

beforeEach(() => {
  installBrowserShims();
  useChatStore.getState().setPreviewFile(null);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

async function clickPreview(answer: string) {
  renderInTheme(<ChatResponse question="Q" answer={answer} />);
  fireEvent.click(await screen.findByRole('button', { name: /^Preview / }));
}

describe('ChatResponse artifact preview', () => {
  it('offers View and Download on the answer card, and View opens the streamed record', async () => {
    kb.streamRecord.mockResolvedValue(new Blob(['a,b'], { type: 'text/csv' }));

    await clickPreview(answerWith(SIGNED));

    expect(screen.getByRole('button', { name: /^Download / })).toBeTruthy();
    await waitFor(() => expect(useChatStore.getState().previewFile?.id).toBe('rec-1'));
    expect(kb.streamRecord).toHaveBeenCalledWith('rec-1', expect.objectContaining({ version: 1 }));
    const preview = useChatStore.getState().previewFile;
    expect(preview).toMatchObject({ name: 'data.csv', version: 1, showDownload: true });
    expect(preview?.url).not.toBe(SIGNED);
    expect(typeof preview?.onVersionChange).toBe('function');
  });

  it.each([
    ['a plain URL', EVIL],
    ['a URL that only looks signed', 'https://evil.example/steal.csv?X-Amz-Signature=x'],
  ])('never previews an untrusted marker URL when the stream fails: %s', async (_label, url) => {
    kb.streamRecord.mockRejectedValue(failure(500));

    await clickPreview(answerWith(url));

    await waitFor(() => expect(kb.streamRecord).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByRole('button', { name: /^Preview / })).toBeTruthy());
    expect(useChatStore.getState().previewFile?.url).not.toBe(url);
  });

  it('never previews an untrusted marker URL when there is no record', async () => {
    await clickPreview(answerWith(EVIL, ''));

    await waitFor(() => expect(screen.getByRole('button', { name: /^Preview / })).toBeTruthy());
    expect(useChatStore.getState().previewFile?.url).not.toBe(EVIL);
  });

  it('still falls back to a signed URL when the stream fails', async () => {
    kb.streamRecord.mockRejectedValue(failure(500));

    await clickPreview(answerWith(SIGNED));

    await waitFor(() => expect(useChatStore.getState().previewFile?.url).toBe(SIGNED));
  });

  it('marks the card unavailable when the artifact was deleted', async () => {
    kb.streamRecord.mockRejectedValue(failure(404));

    await clickPreview(answerWith(SIGNED));

    expect(await screen.findByText('No longer available')).toBeTruthy();
    expect(useChatStore.getState().previewFile?.url).not.toBe(SIGNED);
    expect(kb.streamRecord).toHaveBeenCalledWith('rec-1', expect.objectContaining({ suppressErrorToast: expect.any(Function) }));
  });

  it('QAFIX4 B3: a pptx stored as OTHER / octet-stream previews as its PDF conversion under a presentation badge', async () => {
    const pptx = 'application/vnd.openxmlformats-officedocument.presentationml.presentation';
    kb.streamRecord.mockResolvedValue(new Blob(['%PDF'], { type: 'application/pdf' }));

    await clickPreview(`Done. ::artifact[deck.pptx](${SIGNED}){application/octet-stream|doc-1|rec-1|OTHER|1}`);

    await waitFor(() => expect(useChatStore.getState().previewFile?.type).toBe('application/pdf'));
    expect(kb.streamRecord).toHaveBeenCalledWith('rec-1', expect.objectContaining({ convertTo: 'application/pdf' }));
    expect(useChatStore.getState().previewFile?.sourceType).toBe(pptx);
  });
});

describe('Download in the preview of a file shown as a PDF', () => {
  const PDF = () => new Blob(['%PDF'], { type: 'application/pdf' });

  /** Clicks Download in each layout the chat shows its preview in; none may save the previewed bytes. */
  function downloadFromEveryLayout() {
    const file = useChatStore.getState().previewFile!;
    const savedPreview = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
    for (const Preview of [FilePreviewInlinePanel, FilePreviewFullscreen, FilePreviewMobile]) {
      cleanup();
      renderInTheme(<Preview {...chatPreviewProps(file)} open />);
      fireEvent.click(screen.getByRole('button', { name: 'Download' }));
    }
    expect(savedPreview).not.toHaveBeenCalled();
    savedPreview.mockRestore();
  }

  beforeEach(() => {
    kb.streamRecord.mockResolvedValue(PDF());
    kb.streamDownloadRecord.mockResolvedValue(undefined);
  });

  it('saves the presentation an answer made, in the version shown', async () => {
    await clickPreview(`Done. ::artifact[deck.pptx](${SIGNED}){application/octet-stream|doc-1|rec-1|OTHER|1}`);
    await waitFor(() => expect(useChatStore.getState().previewFile?.type).toBe('application/pdf'));

    downloadFromEveryLayout();
    expect(kb.streamDownloadRecord).toHaveBeenCalledTimes(3);
    expect(kb.streamDownloadRecord).toHaveBeenLastCalledWith('rec-1', 'deck.pptx', expect.objectContaining({ version: 1 }));

    await useChatStore.getState().previewFile!.onVersionChange!(2);
    kb.streamDownloadRecord.mockClear();
    downloadFromEveryLayout();
    expect(kb.streamDownloadRecord).toHaveBeenLastCalledWith('rec-1', 'deck.pptx', expect.objectContaining({ version: 2 }));
  });

  it('saves the presentation attached to a question', async () => {
    const attachment = { recordId: 'att-1', recordName: 'brief.pptx', mimeType: 'application/octet-stream', extension: 'pptx' };
    renderInTheme(<ChatResponse question="Q" answer="A" attachments={[attachment] as never} />);
    fireEvent.click(await screen.findByText(/brief/));
    await waitFor(() => expect(useChatStore.getState().previewFile?.type).toBe('application/pdf'));

    downloadFromEveryLayout();
    expect(kb.streamDownloadRecord).toHaveBeenLastCalledWith('att-1', 'brief.pptx', expect.anything());
  });

  it('saves the presentation a job delivered', async () => {
    await previewJobFile({ id: 'a1', recordId: 'job-1', fileName: 'report.pptx', mimeType: 'application/octet-stream' } as never);

    downloadFromEveryLayout();
    expect(kb.streamDownloadRecord).toHaveBeenLastCalledWith('job-1', 'report.pptx', expect.anything());
  });

  it('says so when the file cannot be downloaded', async () => {
    kb.streamDownloadRecord.mockRejectedValue(failure(500));
    await previewJobFile({ id: 'a1', recordId: 'job-1', fileName: 'report.pptx', mimeType: 'application/octet-stream' } as never);

    downloadFromEveryLayout();
    await waitFor(() =>
      expect(useToastStore.getState().toasts.some((shown) => shown.title === "Couldn't download this file")).toBe(true),
    );
  });
});
