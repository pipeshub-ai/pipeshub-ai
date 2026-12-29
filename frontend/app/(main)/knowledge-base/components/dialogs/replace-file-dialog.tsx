'use client';

import React, { useState, useRef, useCallback, useEffect, useMemo } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { Card } from '@/app/components/ui/card';
import { IconButton } from '@/app/components/ui/icon-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { FileIcon } from '@/app/components/ui/file-icon';
import type { KnowledgeHubNode } from '../../types';
import { useUploadLimits } from '@/lib/hooks/use-upload-limits';
import { useTranslation } from 'react-i18next';
import { WorkspaceRightPanel } from '@/app/(main)/workspace/components/workspace-right-panel';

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
    <Card padding="sm" style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-3)' }}>
      <FileIcon extension={extension ?? undefined} size={20} fallbackIcon="insert_drive_file" />
      <Flex direction="column" style={{ flex: 1, minWidth: 0 }}>
        <Text size="2" truncate title={name} style={{ color: 'var(--text-primary)' }}>
          {name}
        </Text>
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {formatSize(size)}
        </Text>
      </Flex>
      {children}
    </Card>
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
    <WorkspaceRightPanel
      open={open}
      onOpenChange={handleOpenChange}
      title={t('dialog.replaceFile')}
      icon="drive_folder_upload"
      secondaryLabel={t('action.cancel')}
      primaryLabel={isReplacing ? t('common.saving') : t('action.save')}
      primaryDisabled={!replacementFile}
      primaryLoading={isReplacing}
      onPrimaryClick={handleSave}
    >
      <Flex direction="column" gap="5">
        <Flex direction="column" gap="2">
          <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
            {t('dialog.currentFile')}
          </Text>
          <FileRow name={item.name} size={item.sizeInBytes ?? undefined} extension={item.extension} />
        </Flex>

        <Flex direction="column" gap="2">
          <Flex direction="column" gap="1">
            <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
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
                icon="close"
                onClick={() => setReplacementFile(null)}
              />
            </FileRow>
          ) : (
            <Flex
              direction="column"
              align="center"
              justify="center"
              gap="1"
              className="hover-fill"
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
                borderRadius: 'var(--radius-3)',
                background: isDragOver ? 'var(--accent-a2)' : undefined,
                cursor: 'pointer',
                transition: 'background-color var(--motion-micro) var(--motion-ease), border-color var(--motion-micro) var(--motion-ease)',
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
              <MaterialIcon name="add" size={24} color={isDragOver ? 'var(--accent-11)' : 'var(--text-secondary)'} />
              <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                {t('action.upload')}
              </Text>
              <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                {t('dialog.replaceFileLimits', { extension: fileType.toLowerCase(), maxMb: maxFileSizeMB })}
              </Text>
            </Flex>
          )}
        </Flex>
      </Flex>
    </WorkspaceRightPanel>
  );
}
