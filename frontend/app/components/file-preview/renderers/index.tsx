'use client';

import React, { useEffect, useState } from 'react';
import { Flex } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { EmptyState } from '@/app/components/ui/empty-state';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { isLegacyWordDocFile, isPresentationFile } from '../utils';
import type { FilePreviewRendererProps } from '../types';

// Export new specialized renderers
// NOTE: PDFRenderer is NOT exported here — it must be dynamically imported
// (via next/dynamic + ssr:false) to keep pdfjs-dist out of the server bundle.
export { ImageRenderer } from './image-renderer';
export { TextRenderer } from './text-renderer';
export { MarkdownRenderer } from './markdown-renderer';
export { MediaRenderer } from './media-renderer';
export { SpreadsheetRenderer } from './spreadsheet-renderer';
export { DocxRenderer } from './docx-renderer';

/** Where the file can be downloaded from: its URL, or one made for its blob. */
function useDownloadHref({ fileUrl, fileBlob }: Pick<FilePreviewRendererProps, 'fileUrl' | 'fileBlob'>): string {
  const [blobUrl, setBlobUrl] = useState('');

  useEffect(() => {
    if (fileUrl?.trim()) {
      setBlobUrl('');
      return;
    }
    if (!fileBlob || fileBlob.size === 0) {
      setBlobUrl('');
      return;
    }
    const url = URL.createObjectURL(fileBlob);
    setBlobUrl(url);
    return () => {
      URL.revokeObjectURL(url);
    };
  }, [fileUrl, fileBlob]);

  return fileUrl?.trim() ? fileUrl : blobUrl;
}

function DownloadFileButton({ href, fileName }: { href: string; fileName: string }) {
  return (
    <Button asChild>
      <a href={href} download={fileName}>
        <MaterialIcon name="download" size={18} />
        Download file
      </a>
    </Button>
  );
}

// Fallback renderer for unsupported Office documents (e.g. legacy Word .doc when not converted to PDF)
export function DocumentPreview({ fileUrl, fileName, fileType, fileBlob }: FilePreviewRendererProps) {
  const { t } = useTranslation();
  const downloadHref = useDownloadHref({ fileUrl, fileBlob });
  const isLegacyDoc = isLegacyWordDocFile(undefined, fileName);

  return (
    <EmptyState
      icon={<MaterialIcon name="description" size={40} color="var(--text-secondary)" />}
      title={fileName}
      description={
        isPresentationFile(fileType, fileName)
          ? t('recordView.previewConversionFailed', {
              defaultValue: 'Preview conversion failed. You can still download the file.',
            })
          : isLegacyDoc
          ? 'This file is in legacy Word (.doc) format. In-browser preview is not supported here; download it to open in Word, or save a copy as .docx to preview in Pipeshub.'
          : 'Preview not available for this document type. Please download to view.'
      }
      action={downloadHref && <DownloadFileButton href={downloadHref} fileName={fileName} />}
      style={{ height: '100%' }}
    />
  );
}

export function UnknownPreview({ fileName, fileUrl, fileBlob, webUrl, previewRenderable }: FilePreviewRendererProps) {
  const downloadHref = useDownloadHref({ fileUrl, fileBlob });

  return (
    <EmptyState
      icon={<MaterialIcon name="insert_drive_file" size={40} color="var(--text-secondary)" />}
      title={fileName}
      description="Preview not available for this file type"
      action={
        <Flex gap="2" justify="center" wrap="wrap">
          {previewRenderable !== false && downloadHref && <DownloadFileButton href={downloadHref} fileName={fileName} />}
          {webUrl && webUrl.trim() !== '' && (
            <Button intent="secondary" asChild>
              <a href={webUrl} target="_blank" rel="noopener noreferrer">
                <MaterialIcon name="open_in_new" size={18} />
                Open in browser
              </a>
            </Button>
          )}
        </Flex>
      }
      style={{ height: '100%' }}
    />
  );
}
