'use client';

import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { Button } from '@/app/components/ui/button';
import { FileIcon } from '@/app/components/ui/file-icon';
import { IconButton } from '@/app/components/ui/icon-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { FilePreviewProps } from './types';
import { downloadPreviewFile, resolvePreviewIconExtension } from './utils';
import { VersionSwitcher } from './version-switcher';

interface PreviewHeaderProps
  extends Pick<
    FilePreviewProps,
    'file' | 'recordDetails' | 'onChat' | 'latestVersion' | 'onVersionChange' | 'isSwitchingVersion' | 'onDownload'
  > {
  /** A second line under the name. */
  facts?: string;
  /** Where the file lives in its own app. */
  sourceUrl?: string | null;
  canDownload: boolean;
  /** Opens the file's details, where they have no tab. */
  onInfo?: () => void;
  isFullscreen?: boolean;
  onToggleFullscreen?: () => void;
  onClose?: () => void;
  /** Default: "Close". */
  closeLabel?: string;
}

/** The bar over a file preview, the same in the docked, fullscreen and phone previews. */
export function PreviewHeader({
  file,
  recordDetails,
  facts,
  sourceUrl,
  latestVersion,
  onVersionChange,
  isSwitchingVersion,
  onInfo,
  onChat,
  canDownload,
  onDownload,
  isFullscreen,
  onToggleFullscreen,
  onClose,
  closeLabel,
}: PreviewHeaderProps) {
  const { t } = useTranslation();
  return (
    <Flex
      align="center"
      justify="between"
      gap="3"
      style={{
        minHeight: 48,
        padding: 'var(--space-1) var(--space-2) var(--space-1) var(--space-4)',
        flexShrink: 0,
        borderBottom: '1px solid var(--border-subtle)',
        // Translucent so a frosted host (the records preview sidebar) shows through
        background: 'var(--olive-a2)',
      }}
    >
      <Flex align="center" gap="2" style={{ flex: 1, minWidth: 0 }}>
        <FileIcon
          extension={resolvePreviewIconExtension(recordDetails, file.type, file.sourceType)}
          filename={file.name}
          mimeType={file.type}
          size={20}
          fallbackIcon="description"
        />
        <Flex direction="column" style={{ minWidth: 0 }}>
          <Text size="2" weight="medium" truncate title={file.name} style={{ color: 'var(--text-primary)' }}>
            {file.name}
          </Text>
          {facts && (
            <Text size="1" style={{ color: 'var(--text-secondary)', whiteSpace: 'nowrap' }}>
              {facts}
            </Text>
          )}
        </Flex>
        {sourceUrl && (
          <IconButton asChild intent="link" aria-label={t('filePreview.openNamedInSource', { name: file.name })} tooltip={t('filePreview.openInSource')}>
            <a href={sourceUrl} target="_blank" rel="noopener noreferrer" aria-label={t('filePreview.openNamedInSource', { name: file.name })}>
              <MaterialIcon name="open_in_new" size={16} />
            </a>
          </IconButton>
        )}
        {file.version !== undefined && onVersionChange && (
          <VersionSwitcher
            version={file.version}
            latestVersion={latestVersion ?? file.version}
            onVersionChange={onVersionChange}
            isSwitching={isSwitchingVersion}
          />
        )}
        {onInfo && <IconButton icon="info" onClick={onInfo} aria-label={t('filePreview.fileInformation')} tooltip />}
      </Flex>

      {/* .touch-size: these stand close, so on a touch screen each is drawn 44px and none reaches over its neighbour. */}
      <Flex align="center" gap="1" flexShrink="0">
        {onChat && (
          <Button intent="accent" size="sm" icon="assistant" onClick={onChat}>
            {t('kb.chatWithSelection')}
          </Button>
        )}
        {canDownload && (
          <IconButton
            size="md"
            icon="download"
            className="touch-size"
            onClick={() => downloadPreviewFile({ name: file.name, url: file.url, blob: file.blob, onDownload })}
            aria-label={t('action.download')}
            tooltip
          />
        )}
        {onToggleFullscreen && (
          <IconButton
            size="md"
            icon={isFullscreen ? 'close_fullscreen' : 'open_in_full'}
            className="touch-size"
            onClick={onToggleFullscreen}
            aria-label={isFullscreen ? t('recordView.exitFullscreen') : t('recordView.openFullscreen')}
            tooltip
          />
        )}
        {onClose && (
          <IconButton
            size="md"
            icon="close"
            className="touch-size"
            onClick={onClose}
            aria-label={closeLabel ?? t('common.close')}
            tooltip
          />
        )}
      </Flex>
    </Flex>
  );
}
