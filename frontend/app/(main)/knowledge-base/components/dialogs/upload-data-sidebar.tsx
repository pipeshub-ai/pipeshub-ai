'use client';

import { useTranslation } from 'react-i18next';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { sidePanelFrame } from '@/app/components/ui/responsive';
import React, { useState, useRef, useCallback, useEffect, useLayoutEffect } from 'react';
import { Box, Dialog, Flex, Separator, Text, VisuallyHidden } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { Fold } from '@/app/components/ui/fold';
import { IconButton } from '@/app/components/ui/icon-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { FileIcon } from '@/app/components/ui/file-icon';
import { useUploadLimits } from '@/lib/hooks/use-upload-limits';
import { TreeChevron } from '../../sidebar/section-element/tree-chevron';
import { folderLevelsInPath, uploadPathOf } from '../../utils/folder-depth';

// iOS browsers expose `webkitdirectory` but cannot pick folders, so the folder
// section is hidden there. Starts true so server and first client render match.
function useFolderPickerSupport(): boolean {
  const [supported, setSupported] = useState(true);
  useEffect(() => {
    const isIos =
      /iP(hone|ad|od)/.test(navigator.userAgent) ||
      (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
    setSupported(!isIos && 'webkitdirectory' in HTMLInputElement.prototype);
  }, []);
  return supported;
}

function createUploadItemId(prefix: 'file' | 'folder'): string {
  const cryptoApi = typeof globalThis !== 'undefined' ? globalThis.crypto : undefined;
  if (cryptoApi && typeof cryptoApi.randomUUID === 'function') {
    return `${prefix}-${cryptoApi.randomUUID()}`;
  }
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 11)}`;
}

function readAllEntries(reader: FileSystemDirectoryReader): Promise<FileSystemEntry[]> {
  return new Promise((resolve, reject) => {
    const allEntries: FileSystemEntry[] = [];
    const readBatch = () => {
      reader.readEntries((entries) => {
        if (entries.length === 0) {
          resolve(allEntries);
        } else {
          allEntries.push(...entries);
          readBatch();
        }
      }, reject);
    };
    readBatch();
  });
}

// File with relative path for folder uploads
export interface FileWithPath {
  file: File;
  relativePath: string; // e.g., "subfolder/nested/document.pdf"
}

// File/folder item to be uploaded
export interface UploadFileItem {
  id: string;
  name: string;
  size: number;
  type: 'file' | 'folder';
  file?: File;
  files?: File[]; // Keep for backward compatibility
  filesWithPaths?: FileWithPath[]; // For folder uploads with path preservation
}

function toFileItem(file: File): UploadFileItem {
  return { id: createUploadItemId('file'), name: file.name, size: file.size, type: 'file', file };
}

/** The files in a dropped folder, with their paths inside it. */
async function readFolder(folder: FileSystemDirectoryEntry, path = ''): Promise<FileWithPath[]> {
  const found: FileWithPath[] = [];
  for (const entry of await readAllEntries(folder.createReader())) {
    const relativePath = path ? `${path}/${entry.name}` : entry.name;
    if (entry.isDirectory) {
      found.push(...(await readFolder(entry as FileSystemDirectoryEntry, relativePath)));
    } else if (entry.isFile) {
      const file = await new Promise<File>((resolve, reject) => {
        (entry as FileSystemFileEntry).file(resolve, reject);
      });
      found.push({ file, relativePath });
    }
  }
  return found;
}

/** The files and folders of a drop. The browser empties the drop at the first `await`, so its entries are taken before it. */
export async function readDroppedItems(drop: DataTransfer): Promise<UploadFileItem[]> {
  const dropped: UploadFileItem[] = [];
  const folders: FileSystemDirectoryEntry[] = [];
  for (const item of Array.from(drop.items)) {
    const entry = item.webkitGetAsEntry?.();
    if (entry?.isDirectory) {
      folders.push(entry as FileSystemDirectoryEntry);
    } else {
      const file = item.getAsFile();
      if (file) dropped.push(toFileItem(file));
    }
  }
  for (const folder of folders) {
    const filesWithPaths = await readFolder(folder);
    if (filesWithPaths.length === 0) continue;
    dropped.push({
      id: createUploadItemId('folder'),
      name: folder.name,
      size: filesWithPaths.reduce((sum, f) => sum + f.file.size, 0),
      type: 'folder',
      filesWithPaths,
    });
  }
  return dropped;
}

interface DropZoneProps {
  type: 'file' | 'folder';
  onDrop: (items: UploadFileItem[]) => void;
  /**
   * A small add button for the section's header once items are already selected.
   * Hides the large dashed drop area so lists can use the vertical space.
   */
  compact?: boolean;
}

function DropZone({ type, onDrop, compact = false }: DropZoneProps) {
  const { t } = useTranslation();
  const [isDragOver, setIsDragOver] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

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

  const processFiles = useCallback(
    (files: FileList | File[]) => {
      const items = Array.from(files).map(toFileItem);

      if (items.length > 0) {
        onDrop(items);
      }
    },
    [onDrop]
  );

  const handleDrop = useCallback(
    async (e: React.DragEvent) => {
      e.preventDefault();
      e.stopPropagation();
      setIsDragOver(false);

      const { files } = e.dataTransfer;

      if (type === 'folder') {
        const folders = (await readDroppedItems(e.dataTransfer)).filter((item) => item.type === 'folder');
        if (folders.length > 0) {
          onDrop(folders);
        }
      } else if (type === 'file' && files) {
        processFiles(files);
      }
    },
    [type, onDrop, processFiles]
  );

  const handleClick = useCallback(() => {
    inputRef.current?.click();
  }, []);

  const handleInputChange = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      const { files } = e.target;
      if (files) {
        if (type === 'folder') {
          const folderMap = new Map<string, FileWithPath[]>();

          Array.from(files).forEach((file) => {
            const pathParts = file.webkitRelativePath.split('/');
            const folderName = pathParts[0];
            const relativePath = pathParts.slice(1).join('/');

            if (!folderMap.has(folderName)) {
              folderMap.set(folderName, []);
            }
            folderMap.get(folderName)?.push({ file, relativePath });
          });

          const items: UploadFileItem[] = [];
          folderMap.forEach((folderFiles, folderName) => {
            if (folderFiles.length === 0) return;
            const totalSize = folderFiles.reduce((sum, f) => sum + f.file.size, 0);
            items.push({
              id: createUploadItemId('folder'),
              name: folderName,
              size: totalSize,
              type: 'folder',
              filesWithPaths: folderFiles,
            });
          });

          if (items.length > 0) {
            onDrop(items);
          }
        } else {
          processFiles(files);
        }
      }
      e.target.value = '';
    },
    [type, onDrop, processFiles]
  );

  const inputProps =
    type === 'folder'
      ? { webkitdirectory: '', directory: '', multiple: true }
      : { multiple: true };

  const hiddenInput = (
    <input
      ref={inputRef}
      type="file"
      data-testid={`upload-input-${type}${compact ? '-compact' : ''}`}
      style={{ display: 'none' }}
      onChange={handleInputChange}
      {...inputProps}
    />
  );

  if (compact) {
    return (
      <>
        {hiddenInput}
        <IconButton
          intent="secondary"
          icon="add"
          tooltip
          onClick={handleClick}
          aria-label={type === 'file' ? t('kb.upload.addFiles') : t('kb.upload.addFolder')}
          data-testid={`upload-add-${type}-compact`}
        />
      </>
    );
  }

  return (
    <Flex
      direction="column"
      align="center"
      justify="center"
      gap="1"
      className="hover-fill"
      role="button"
      tabIndex={0}
      aria-label={type === 'file' ? t('kb.upload.addFiles') : t('kb.upload.addFolder')}
      data-upload-dropzone=""
      onClick={handleClick}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          handleClick();
        }
      }}
      onDragOver={handleDragOver}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
      style={{
        flex: 1,
        minHeight: 0,
        padding: 'var(--space-4)',
        border: `1px dashed ${isDragOver ? 'var(--accent-9)' : 'var(--slate-7)'}`,
        borderRadius: 'var(--radius-3)',
        background: isDragOver ? 'var(--accent-a2)' : undefined,
        cursor: 'pointer',
        transition: 'background-color var(--motion-micro) var(--motion-ease), border-color var(--motion-micro) var(--motion-ease)',
      }}
    >
      {hiddenInput}
      <MaterialIcon name="add" size={24} color={isDragOver ? 'var(--accent-11)' : 'var(--text-secondary)'} />
      <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
        {t('action.upload')}
      </Text>
      <Text size="1" align="center" style={{ color: 'var(--text-secondary)' }}>
        {type === 'file' ? t('kb.upload.addFiles') : t('kb.upload.addFolder')}
      </Text>
    </Flex>
  );
}

// Scrollable list that surfaces clear affordances (visible scrollbar, edge
// shadows, and a "more below" chip) so users can tell when there is content
// above/below the visible area. File/folder items share the same background
// as the container, so a plain fade-to-bg gradient is invisible - we use a
// dark inset shadow plus an explicit chip instead.
interface ScrollableListProps {
  children: React.ReactNode;
}

function ScrollableList({ children }: ScrollableListProps) {
  const { t } = useTranslation();
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const [showTopFade, setShowTopFade] = useState(false);
  const [showBottomFade, setShowBottomFade] = useState(false);

  const updateFades = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    const { scrollTop, scrollHeight, clientHeight } = el;
    const canScroll = scrollHeight > clientHeight + 1;
    setShowTopFade(canScroll && scrollTop > 4);
    setShowBottomFade(canScroll && scrollTop + clientHeight < scrollHeight - 4);
  }, []);

  useLayoutEffect(() => {
    updateFades();
  }, [children, updateFades]);

  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const ro = new ResizeObserver(updateFades);
    ro.observe(el);
    el.addEventListener('scroll', updateFades, { passive: true });
    return () => {
      ro.disconnect();
      el.removeEventListener('scroll', updateFades);
    };
  }, [updateFades]);

  return (
    <Box
      style={{
        position: 'relative',
        flex: 1,
        minHeight: 0,
        minWidth: 0,
        width: '100%',
        overflow: 'hidden',
        display: 'flex',
        flexDirection: 'column',
      }}
    >
      {showTopFade && (
        <Box
          style={{
            position: 'absolute',
            top: 0,
            left: 0,
            right: 0,
            height: '20px',
            pointerEvents: 'none',
            zIndex: 1,
            boxShadow: 'inset 0 12px 12px -8px rgba(0, 0, 0, 0.12)',
          }}
        />
      )}
      <Box
        ref={scrollRef}
        data-upload-scroll-area=""
        style={{
          flex: 1,
          minHeight: 0,
          minWidth: 0,
          width: '100%',
          maxHeight: '100%',
          overflow: 'auto',
        }}
      >
        {children}
      </Box>
      {showBottomFade && (
        <>
          <Box
            style={{
              position: 'absolute',
              bottom: 0,
              left: 0,
              right: 0,
              height: '28px',
              pointerEvents: 'none',
              zIndex: 1,
              boxShadow: 'inset 0 -14px 14px -8px rgba(0, 0, 0, 0.14)',
            }}
          />
          <Flex
            justify="center"
            style={{
              position: 'absolute',
              bottom: 'var(--space-2)',
              left: 0,
              right: 0,
              pointerEvents: 'none',
              zIndex: 2,
            }}
          >
            <Badge style={{ background: 'var(--surface-raised)', boxShadow: 'var(--shadow-1)' }}>{t('kb.upload.moreBelow')}</Badge>
          </Flex>
        </>
      )}
    </Box>
  );
}

interface UploadedItemProps {
  item: UploadFileItem;
  onRemove: (id: string) => void;
}

function UploadedItem({ item, onRemove }: UploadedItemProps) {
  const { t } = useTranslation();

  return (
    <Card
      padding="sm"
      data-testid="upload-selected-file-row"
      data-name={item.name}
      style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)' }}
    >
      <FileIcon filename={item.name} size={20} />
      <Flex direction="column" style={{ minWidth: 0, flex: 1 }}>
        <Text size="2" truncate title={item.name} style={{ color: 'var(--text-primary)' }}>
          {item.name}
        </Text>
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {formatBytes(item.size)}
        </Text>
      </Flex>
      <IconButton
        icon="close"
        onClick={() => onRemove(item.id)}
        data-testid="upload-selected-file-remove"
        aria-label={t('kb.upload.removeNamed', { name: item.name })}
      />
    </Card>
  );
}

/** Tree node built from a folder upload's relative paths. */
interface FolderTreeNode {
  name: string;
  /** Path relative to the root folder contents (`''` for the root itself). */
  path: string;
  kind: 'folder' | 'file';
  size?: number;
  children: FolderTreeNode[];
}

function buildFolderTree(rootName: string, filesWithPaths: FileWithPath[]): FolderTreeNode {
  const root: FolderTreeNode = {
    name: rootName,
    path: '',
    kind: 'folder',
    children: [],
  };

  const folderIndex = new Map<string, FolderTreeNode>([['', root]]);

  const ensureFolder = (folderPath: string): FolderTreeNode => {
    const existing = folderIndex.get(folderPath);
    if (existing) return existing;

    const parts = folderPath.split('/').filter(Boolean);
    const parentPath = parts.slice(0, -1).join('/');
    const parent = ensureFolder(parentPath);
    const node: FolderTreeNode = {
      name: parts[parts.length - 1] ?? folderPath,
      path: folderPath,
      kind: 'folder',
      children: [],
    };
    parent.children.push(node);
    folderIndex.set(folderPath, node);
    return node;
  };

  for (const { file, relativePath } of filesWithPaths) {
    const parts = relativePath.split('/').filter(Boolean);
    if (parts.length === 0) continue;

    const fileName = parts[parts.length - 1];
    const parentPath = parts.slice(0, -1).join('/');
    const parent = ensureFolder(parentPath);
    parent.children.push({
      name: fileName,
      path: relativePath,
      kind: 'file',
      size: file.size,
      children: [],
    });
  }

  const sortNodes = (nodes: FolderTreeNode[]) => {
    nodes.sort((a, b) => {
      if (a.kind !== b.kind) return a.kind === 'folder' ? -1 : 1;
      return a.name.localeCompare(b.name);
    });
    nodes.forEach((n) => {
      if (n.children.length > 0) sortNodes(n.children);
    });
  };
  sortNodes(root.children);

  return root;
}

interface FolderTreeRowProps {
  node: FolderTreeNode;
  depth: number;
  onRemovePath: (path: string) => void;
}

function FolderTreeRow({ node, depth, onRemovePath }: FolderTreeRowProps) {
  const { t } = useTranslation();
  const [isExpanded, setIsExpanded] = useState(true);
  const isFolder = node.kind === 'folder';

  return (
    <>
      <Flex
        align="center"
        gap="2"
        className="hover-fill"
        data-testid="upload-folder-tree-row"
        data-kind={node.kind}
        data-path={node.path}
        data-name={node.name}
        style={{
          padding: '0 var(--space-1)',
          paddingLeft: depth * 16,
          borderRadius: 'var(--radius-2)',
        }}
      >
        <TreeChevron
          name={node.name}
          label={isExpanded ? t('kb.upload.collapseFolder') : t('kb.upload.expandFolder')}
          open={isExpanded}
          onToggle={node.children.length > 0 ? () => setIsExpanded((v) => !v) : undefined}
        />
        {isFolder ? (
          <MaterialIcon name="folder" size={16} color="var(--accent-11)" style={{ flexShrink: 0 }} />
        ) : (
          <FileIcon filename={node.name} size={16} />
        )}
        <Text size="2" truncate title={node.name} style={{ color: 'var(--text-primary)' }}>
          {node.name}
        </Text>
        {!isFolder && node.size != null && (
          <Text size="1" style={{ color: 'var(--text-secondary)', flexShrink: 0 }}>
            {formatBytes(node.size)}
          </Text>
        )}
        <IconButton
          icon="close"
          onClick={() => onRemovePath(node.path)}
          data-testid="upload-folder-tree-remove"
          aria-label={t('kb.upload.removeNamed', { name: node.name })}
          style={{ marginLeft: 'auto', flexShrink: 0 }}
        />
      </Flex>
      {isFolder && (
        <Fold open={isExpanded}>
          {node.children.map((child) => (
            <FolderTreeRow
              key={`${child.kind}:${child.path}`}
              node={child}
              depth={depth + 1}
              onRemovePath={onRemovePath}
            />
          ))}
        </Fold>
      )}
    </>
  );
}

interface UploadedFolderItemProps {
  item: UploadFileItem;
  onRemoveFolder: (id: string) => void;
  onRemovePath: (folderId: string, path: string) => void;
}

function UploadedFolderItem({ item, onRemoveFolder, onRemovePath }: UploadedFolderItemProps) {
  const tree = buildFolderTree(item.name, item.filesWithPaths ?? []);
  const fileCount = item.filesWithPaths?.length ?? 0;

  return (
    <Card padding="sm" data-testid="upload-folder-tree" data-folder-name={item.name}>
      <Text as="div" size="1" mb="1" style={{ color: 'var(--text-secondary)' }}>
        {fileCount} {fileCount === 1 ? 'file' : 'files'} · {formatBytes(item.size)}
      </Text>
      <FolderTreeRow
        node={tree}
        depth={0}
        onRemovePath={(path) => {
          if (path === '') {
            onRemoveFolder(item.id);
          } else {
            onRemovePath(item.id, path);
          }
        }}
      />
    </Card>
  );
}

interface UploadSectionProps {
  title: string;
  hint: string;
  /** How much is picked, with the way to pick more; left out while nothing is. */
  picked?: { label: string; add: React.ReactNode };
  children: React.ReactNode;
}

function UploadSection({ title, hint, picked, children }: UploadSectionProps) {
  return (
    <Flex direction="column" gap="3" style={{ minHeight: 0, minWidth: 0 }}>
      <Flex align="start" justify="between" gap="3" flexShrink="0">
        <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
          <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
            {title}
          </Text>
          <Text size="1" style={{ color: 'var(--text-secondary)' }}>
            {hint}
          </Text>
        </Flex>
        {picked && (
          <Flex align="center" gap="2" flexShrink="0">
            <Badge>{picked.label}</Badge>
            {picked.add}
          </Flex>
        )}
      </Flex>
      {children}
    </Flex>
  );
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export interface UploadDataSidebarProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Return false to keep the picked files in the panel (nothing was uploaded). */
  onSave: (items: UploadFileItem[]) => boolean | void;
  isSaving?: boolean;
  /** Folder levels that can still be added under the upload target. */
  remainingFolderLevels?: number;
  maxFolderDepth?: number;
  /** What was dropped on the page behind the panel; each new list is added to the selection. */
  droppedItems?: UploadFileItem[];
  /** Extra content above the footer. Editions plug it in via config.ts. */
  extras?: React.ReactNode;
}

export function UploadDataSidebar({
  open,
  onOpenChange,
  onSave,
  isSaving = false,
  remainingFolderLevels = Infinity,
  maxFolderDepth,
  droppedItems,
  extras,
}: UploadDataSidebarProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const [fileItems, setFileItems] = useState<UploadFileItem[]>([]);
  const [folderItems, setFolderItems] = useState<UploadFileItem[]>([]);
  const { maxFileSizeMB } = useUploadLimits();

  const handleAddFiles = useCallback((items: UploadFileItem[]) => {
    setFileItems((prev) => [...prev, ...items]);
  }, []);

  const handleAddFolders = useCallback((items: UploadFileItem[]) => {
    setFolderItems((prev) => [...prev, ...items]);
  }, []);

  useEffect(() => {
    if (!droppedItems) return;
    // By id: React runs effects twice in development.
    const added = (prev: UploadFileItem[], type: UploadFileItem['type']) => [
      ...prev,
      ...droppedItems.filter((item) => item.type === type && !prev.some((p) => p.id === item.id)),
    ];
    setFileItems((prev) => added(prev, 'file'));
    setFolderItems((prev) => added(prev, 'folder'));
  }, [droppedItems]);

  const handleRemoveFile = useCallback((id: string) => {
    setFileItems((prev) => prev.filter((item) => item.id !== id));
  }, []);

  const handleRemoveFolder = useCallback((id: string) => {
    setFolderItems((prev) => prev.filter((item) => item.id !== id));
  }, []);

  /** Remove a file or nested folder path from a selected folder upload. */
  const handleRemoveFolderPath = useCallback((folderId: string, path: string) => {
    setFolderItems((prev) =>
      prev
        .map((item) => {
          if (item.id !== folderId) return item;
          const remaining = (item.filesWithPaths ?? []).filter((f) => {
            if (f.relativePath === path) return false;
            // Nested folder: drop every file under this path prefix.
            if (f.relativePath.startsWith(`${path}/`)) return false;
            return true;
          });
          if (remaining.length === 0) return null;
          return {
            ...item,
            filesWithPaths: remaining,
            size: remaining.reduce((sum, f) => sum + f.file.size, 0),
          };
        })
        .filter((item): item is UploadFileItem => item != null),
    );
  }, []);

  const handleSave = useCallback(() => {
    const allItems = [...fileItems, ...folderItems];
    if (allItems.length > 0) {
      if (onSave(allItems) === false) return;
      setFileItems([]);
      setFolderItems([]);
    }
  }, [fileItems, folderItems, onSave]);

  const handleOpenChange = useCallback(
    (isOpen: boolean) => {
      if (!isOpen) {
        setFileItems([]);
        setFolderItems([]);
      }
      onOpenChange(isOpen);
    },
    [onOpenChange]
  );

  const hasItems = fileItems.length > 0 || folderItems.length > 0;

  // Save stays disabled while the selected folders nest past the limit; the
  // user trims the selection with the remove buttons until it fits.
  const exceedsFolderDepth = folderItems.some((item) =>
    (item.filesWithPaths ?? []).some(
      (f) => folderLevelsInPath(uploadPathOf(item.name, f.relativePath, f.file.name)) > remainingFolderLevels,
    ),
  );
  const foldersAllowed = remainingFolderLevels > 0;
  const supportsFolderPicker = useFolderPickerSupport();

  return (
    <Dialog.Root open={open} onOpenChange={handleOpenChange}>
      <Dialog.Content
        className="side-panel-slide"
        data-upload-data-dialog=""
        onInteractOutside={(event) => event.preventDefault()}
        // Start on the first drop zone, not the Documentation link in the header.
        onOpenAutoFocus={(event) => {
          const zone = (event.currentTarget as HTMLElement | null)?.querySelector<HTMLElement>('[data-upload-dropzone]');
          if (zone) {
            event.preventDefault();
            zone.focus();
          }
        }}
        style={{
          ...sidePanelFrame(isMobile),
          padding: 0,
          margin: 0,
          background: 'var(--frost-bg)',
          border: '1px solid var(--border-subtle)',
          borderRadius: isMobile ? 0 : 'var(--radius-5)',
          backdropFilter: 'var(--frost-filter)',
          boxShadow: '0 20px 48px 0 rgba(0, 0, 0, 0.25)',
          overflow: 'hidden',
          display: 'flex',
          flexDirection: 'column',
          minWidth: 0,
          transform: 'none',
        }}
      >
        <VisuallyHidden>
          <Dialog.Title>{t('kb.upload.title')}</Dialog.Title>
        </VisuallyHidden>
        {/* Header */}
        <Flex
          align="center"
          justify="between"
          gap="2"
          style={{
            padding: 'var(--space-2) var(--space-3) var(--space-2) var(--space-4)',
            borderBottom: '1px solid var(--border-subtle)',
            flexShrink: 0,
          }}
        >
          <Flex align="center" gap="2" style={{ minWidth: 0 }}>
            <MaterialIcon name="file_upload" size={24} color="var(--text-primary)" />
            <Text size="3" weight="medium" truncate style={{ color: 'var(--text-primary)' }}>
              {t('kb.upload.title')}
            </Text>
          </Flex>
          <Flex align="center" gap="2" flexShrink="0">
            <Button
              intent="quiet"
              icon="open_in_new"
              onClick={() => window.open('https://docs.pipeshub.com', '_blank')}
            >
              {t('kb.upload.documentation')}
            </Button>
            <IconButton
              size="md"
              aria-label={t('common.close')}
              icon="close"
              onClick={() => handleOpenChange(false)}
            />
          </Flex>
        </Flex>

        {/* Content */}
        <Box
          style={{
            flex: 1,
            display: 'grid',
            gridTemplateRows: supportsFolderPicker ? 'minmax(0, 1fr) auto minmax(0, 1fr)' : 'minmax(0, 1fr)',
            gap: 'var(--space-4)',
            minHeight: 0,
            padding: 'var(--space-4)',
          }}
        >
          <UploadSection
            title={t('kb.upload.filesTitle')}
            hint={t('kb.upload.filesHint', { maxMb: maxFileSizeMB })}
            picked={
              fileItems.length > 0
                ? {
                    label: t('kb.upload.fileCount', { count: fileItems.length }),
                    add: <DropZone type="file" onDrop={handleAddFiles} compact />,
                  }
                : undefined
            }
          >
            {fileItems.length > 0 ? (
              <ScrollableList>
                <Flex direction="column" gap="2">
                  {fileItems.map((item) => (
                    <UploadedItem key={item.id} item={item} onRemove={handleRemoveFile} />
                  ))}
                </Flex>
              </ScrollableList>
            ) : (
              <DropZone type="file" onDrop={handleAddFiles} />
            )}
          </UploadSection>

          {supportsFolderPicker && (
            <>
              <Flex align="center" gap="3">
                <Separator style={{ flex: 1 }} />
                <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                  {t('kb.upload.or')}
                </Text>
                <Separator style={{ flex: 1 }} />
              </Flex>

              <UploadSection
                title={t('kb.upload.foldersTitle')}
                hint={t('kb.upload.foldersHint', { maxMb: maxFileSizeMB })}
                picked={
                  folderItems.length > 0
                    ? {
                        label: t('kb.upload.folderCount', { count: folderItems.length }),
                        add: <DropZone type="folder" onDrop={handleAddFolders} compact />,
                      }
                    : undefined
                }
              >
                {folderItems.length > 0 && (
                  <ScrollableList>
                    <Flex direction="column" gap="2">
                      {folderItems.map((item) => (
                        <UploadedFolderItem
                          key={item.id}
                          item={item}
                          onRemoveFolder={handleRemoveFolder}
                          onRemovePath={handleRemoveFolderPath}
                        />
                      ))}
                    </Flex>
                  </ScrollableList>
                )}

                {exceedsFolderDepth && (
                  <Text size="1" color="red" data-testid="upload-depth-warning">
                    {t('kb.upload.depthWarning', { count: remainingFolderLevels, max: maxFolderDepth })}
                  </Text>
                )}

                {folderItems.length === 0 && foldersAllowed && <DropZone type="folder" onDrop={handleAddFolders} />}

                {folderItems.length === 0 && !foldersAllowed && (
                  <Text size="1" style={{ color: 'var(--text-secondary)' }} data-testid="upload-folder-limit-reached">
                    {t('kb.upload.folderLimitReached', { max: maxFolderDepth })}
                  </Text>
                )}
              </UploadSection>
            </>
          )}
        </Box>

        {extras ? (
          <Box style={{ padding: 'var(--space-2) var(--space-4)', flexShrink: 0 }}>{extras}</Box>
        ) : null}

        {/* Footer */}
        <Flex
          align="center"
          justify="end"
          gap="2"
          style={{
            padding: 'var(--space-3) var(--space-4)',
            borderTop: '1px solid var(--border-subtle)',
            flexShrink: 0,
          }}
        >
          <Button
            intent="secondary"
            data-testid="upload-sidebar-cancel"
            onClick={() => handleOpenChange(false)}
          >
            {t('action.cancel')}
          </Button>
          <Button
            data-testid="upload-sidebar-save"
            onClick={handleSave}
            disabled={!hasItems || exceedsFolderDepth}
            loading={isSaving}
          >
            {t('action.upload')}
          </Button>
        </Flex>
      </Dialog.Content>
    </Dialog.Root>
  );
}
