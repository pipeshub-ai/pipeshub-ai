'use client';

import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { sidePanelFrame } from '@/app/components/ui/responsive';
import React, { useState, useRef, useCallback, useEffect, useMemo } from 'react';
import { Dialog, Flex, Box, Text, Button, IconButton } from '@radix-ui/themes';
import { LoadingButton } from '@/app/components/ui/loading-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { FileIcon } from '@/app/components/ui/file-icon';
import type { KnowledgeHubNode } from '../../types';
import { useUploadLimits } from '@/lib/hooks/use-upload-limits';
import { useTranslation } from 'react-i18next';

// File type to MIME type mapping
const FILE_TYPE_MIME_MAP: Record<string, string[]> = {
  PDF: ['application/pdf'],
  DOCX: ['application/vnd.openxmlformats-officedocument.wordprocessingml.document'],
  DOC: ['application/msword'],
  TXT: ['text/plain'],
  PNG: ['image/png'],
  JPG: ['image/jpeg'],
  JPEG: ['image/jpeg'],
  XLS: ['application/vnd.ms-excel'],
  XLSX: ['application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'],
  PPT: ['application/vnd.ms-powerpoint'],
  PPTX: ['application/vnd.openxmlformats-officedocument.presentationml.presentation'],
  // A browser gives a file's type in lower case.
  DOCM: ['application/vnd.ms-word.document.macroenabled.12'],
  XLSM: ['application/vnd.ms-excel.sheet.macroenabled.12'],
  PPTM: ['application/vnd.ms-powerpoint.presentation.macroenabled.12'],
  DOTX: ['application/vnd.openxmlformats-officedocument.wordprocessingml.template'],
  POTX: ['application/vnd.openxmlformats-officedocument.presentationml.template'],
  CSV: ['text/csv'],
  JSON: ['application/json'],
  MD: ['text/markdown', 'text/x-markdown', 'application/x-markdown', 'text/plain'],
  MARKDOWN: ['text/markdown', 'text/x-markdown', 'application/x-markdown', 'text/plain'],
  MDX: ['text/mdx', 'text/markdown', 'text/plain'],
  YAML: ['application/x-yaml', 'text/yaml', 'application/yaml', 'text/plain'],
  YML: ['application/x-yaml', 'text/yaml', 'application/yaml', 'text/plain'],
};

interface ReplaceFileDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  item: KnowledgeHubNode | null;
  onReplace: (item: KnowledgeHubNode, newFile: File) => void;
  isReplacing?: boolean;
}

function formatSize(bytes: number | undefined): string {
  if (!bytes) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function FileRow({
  name,
  size,
  extension,
  children,
}: {
  name: string;
  size: number | undefined;
  extension: string | null | undefined;
  children?: React.ReactNode;
}) {
  return (
    <Flex
      align="center"
      gap="3"
      style={{ padding: 'var(--space-3)', borderRadius: 'var(--radius-2)', border: '1px solid var(--olive-4)' }}
    >
      <FileIcon extension={extension ?? undefined} size={20} fallbackIcon="insert_drive_file" />
      <Flex direction="column" style={{ flex: 1, minWidth: 0 }}>
        <Text size="2" truncate title={name} style={{ color: 'var(--slate-12)' }}>
          {name}
        </Text>
        <Text size="1" style={{ color: 'var(--slate-11)' }}>
          {formatSize(size)}
        </Text>
      </Flex>
      {children}
    </Flex>
  );
}

export function ReplaceFileDialog({
  open,
  onOpenChange,
  item,
  onReplace,
  isReplacing = false,
}: ReplaceFileDialogProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const [replacementFile, setReplacementFile] = useState<File | null>(null);
  const [rejection, setRejection] = useState<{ reason: 'type' | 'size'; name: string } | null>(null);
  const [isDragOver, setIsDragOver] = useState(false);
  const { maxFileSizeBytes, maxFileSizeMB } = useUploadLimits();
  const inputRef = useRef<HTMLInputElement>(null);

  // Get accepted MIME types based on current file type
  const fileType = item?.extension?.toUpperCase() || 'PDF';
  // A type not listed takes a file with its own extension, not a PDF.
  const acceptedMimeTypes = useMemo(() => FILE_TYPE_MIME_MAP[fileType] ?? [], [fileType]);

  // Some browsers/OSes report an empty MIME for uncommon text formats (e.g. .md, .mdx),
  // so fall back to matching the file extension against the item's extension when needed.
  const isAcceptedFile = useCallback(
    (file: File): boolean => {
      if (acceptedMimeTypes.includes(file.type)) return true;
      const ext = file.name.split('.').pop()?.toLowerCase() ?? '';
      return ext === fileType.toLowerCase();
    },
    [acceptedMimeTypes, fileType]
  );
  // Reset state when dialog closes
  useEffect(() => {
    if (!open) {
      setReplacementFile(null);
      setRejection(null);
      setIsDragOver(false);
    }
  }, [open]);

  // Only a size rejection depends on the limit; a wrong type still explains why Save is off.
  useEffect(() => setRejection((r) => (r?.reason === 'size' ? null : r)), [maxFileSizeBytes]);

  const pickFile = useCallback(
    (file: File) => {
      if (!isAcceptedFile(file)) {
        setRejection({ reason: 'type', name: file.name });
      } else if (file.size > maxFileSizeBytes) {
        setRejection({ reason: 'size', name: file.name });
      } else {
        setRejection(null);
        setReplacementFile(file);
      }
    },
    [isAcceptedFile, maxFileSizeBytes]
  );

  const handleDragOver = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragOver(true);
  }, []);

  const handleDragLeave = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragOver(false);
  }, []);

  const handleDrop = useCallback(
    (e: React.DragEvent) => {
      e.preventDefault();
      e.stopPropagation();
      setIsDragOver(false);

      const files = e.dataTransfer.files;
      if (files.length > 0) {
        pickFile(files[0]);
      }
    },
    [pickFile]
  );

  const handleClick = useCallback(() => {
    inputRef.current?.click();
  }, []);

  const handleInputChange = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      const files = e.target.files;
      if (files && files.length > 0) {
        pickFile(files[0]);
      }
      e.target.value = '';
    },
    [pickFile]
  );

  const handleSave = useCallback(() => {
    if (item && replacementFile) {
      onReplace(item, replacementFile);
    }
  }, [item, replacementFile, onReplace]);

  const handleOpenChange = useCallback(
    (isOpen: boolean) => {
      if (!isOpen) {
        setReplacementFile(null);
        setRejection(null);
        setIsDragOver(false);
      }
      onOpenChange(isOpen);
    },
    [onOpenChange]
  );


  if (!item) return null;

  return (
    <Dialog.Root open={open} onOpenChange={handleOpenChange}>
      <Dialog.Content
        className="side-panel-slide"
        style={{
          ...sidePanelFrame(isMobile),
          padding: 0,
          margin: 0,
          border: '1px solid var(--olive-3)',
          borderRadius: isMobile ? 0 : 'var(--radius-2)',
          boxShadow: '0 20px 48px 0 rgba(0, 0, 0, 0.25)',
          overflow: 'hidden',
          display: 'flex',
          flexDirection: 'column',
          transform: 'none',
        }}
      >
        {/* Header */}
        <Flex
          align="center"
          justify="between"
          style={{
            padding: 'var(--space-2) var(--space-2) var(--space-2) var(--space-4)',
            borderBottom: '1px solid var(--olive-3)',
            background: 'var(--effects-translucent)',
            backdropFilter: 'var(--frost-filter-subtle)',
          }}
        >
          <Flex align="center" gap="2">
            <MaterialIcon name="drive_folder_upload" size={24} color="var(--slate-12)" />
            <Dialog.Title size="2" weight="medium" mb="0" style={{ color: 'var(--slate-12)' }}>
              {t('dialog.replaceFile')}
            </Dialog.Title>
          </Flex>
          <IconButton
            aria-label={t('common.close')}
            variant="ghost"
            // Radix ghost buttons pull out by their padding; keep the header's own inset
            style={{ margin: 0 }}
            color="gray"
            size="2"
            onClick={() => handleOpenChange(false)}
          >
            <MaterialIcon name="close" size={16} color="var(--slate-11)" />
          </IconButton>
        </Flex>

        {/* Content */}
        <Box
          className="no-scrollbar"
          style={{
            flex: 1,
            overflowY: 'auto',
            padding: 'var(--space-4)',
            background: 'var(--frost-bg-strong)',
            backdropFilter: 'var(--frost-filter)',
          }}
        >
          <Flex direction="column" gap="5">
            <Flex direction="column" gap="2">
              <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
                {t('dialog.currentFile')}
              </Text>
              <FileRow name={item.name} size={item.sizeInBytes ?? undefined} extension={item.extension} />
            </Flex>

            <Flex direction="column" gap="2">
              <Flex direction="column" gap="1">
                <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
                  {t('dialog.newFile')}
                </Text>
                {rejection && (
                  <Text size="1" role="alert" style={{ color: 'var(--red-11)' }}>
                    {rejection.reason === 'size'
                      ? t('chat.attachments.fileTooLarge', { names: rejection.name, maxMb: maxFileSizeMB })
                      : t('kb.replaceFileWrongType', { extension: fileType.toLowerCase() })}
                  </Text>
                )}
              </Flex>

              {replacementFile ? (
                <FileRow name={replacementFile.name} size={replacementFile.size} extension={fileType}>
                  <IconButton
                    aria-label={t('action.remove')}
                    variant="ghost"
                    color="gray"
                    size="1"
                    style={{ margin: 0 }}
                    onClick={() => setReplacementFile(null)}
                  >
                    <MaterialIcon name="close" size={16} color="var(--slate-11)" />
                  </IconButton>
                </FileRow>
              ) : (
                <Flex
                  direction="column"
                  align="center"
                  justify="center"
                  gap="1"
                  role="button"
                  tabIndex={0}
                  onClick={handleClick}
                  onKeyDown={(e) => {
                    if (e.key !== 'Enter' && e.key !== ' ') return;
                    e.preventDefault();
                    handleClick();
                  }}
                  onDragOver={handleDragOver}
                  onDragLeave={handleDragLeave}
                  onDrop={handleDrop}
                  style={{
                    minHeight: 200,
                    padding: 'var(--space-6)',
                    border: `1px dashed ${isDragOver ? 'var(--accent-9)' : 'var(--slate-7)'}`,
                    borderRadius: 'var(--radius-2)',
                    background: isDragOver ? 'var(--accent-a2)' : 'transparent',
                    cursor: 'pointer',
                    transition: 'background-color 150ms ease, border-color 150ms ease',
                  }}
                >
                  <input
                    ref={inputRef}
                    type="file"
                    style={{ display: 'none' }}
                    accept={[...acceptedMimeTypes, `.${fileType.toLowerCase()}`].join(',')}
                    // The zone opens the picker; the picker's own click must not open it again
                    onClick={(e) => e.stopPropagation()}
                    onChange={handleInputChange}
                  />
                  <MaterialIcon name="add" size={24} color={isDragOver ? 'var(--accent-11)' : 'var(--slate-11)'} />
                  <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
                    {t('action.upload')}
                  </Text>
                  <Text size="1" style={{ color: 'var(--slate-11)' }}>
                    {t('dialog.replaceFileLimits', { extension: fileType.toLowerCase(), maxMb: maxFileSizeMB })}
                  </Text>
                </Flex>
              )}
            </Flex>
          </Flex>
        </Box>

        {/* Footer */}
        <Flex
          align="center"
          justify="end"
          gap="2"
          style={{
            padding: 'var(--space-3) var(--space-4)',
            borderTop: '1px solid var(--olive-3)',
            background: 'var(--effects-translucent)',
            backdropFilter: 'var(--frost-filter-subtle)',
          }}
        >
          <Button
            variant="outline"
            color="gray"
            size="2"
            onClick={() => handleOpenChange(false)}
            disabled={isReplacing}
          >
            {t('action.cancel')}
          </Button>
          <LoadingButton
            variant="solid"
            size="2"
            onClick={handleSave}
            disabled={!replacementFile}
            loading={isReplacing}
            loadingLabel={t('common.saving')}
          >
            {t('action.save')}
          </LoadingButton>
        </Flex>
      </Dialog.Content>
    </Dialog.Root>
  );
}
