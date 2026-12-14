'use client';

import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { sidePanelFrame } from '@/app/components/ui/responsive';
import { Box, Flex, Text, IconButton, Dialog, VisuallyHidden } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { KbNodeNameIcon } from '../../utils/kb-node-name-icon';
import type { NodeType } from '../../types';
import type { KnowledgeHubApiResponse, KnowledgeHubNode } from '../../types';
import { isKbCollectionsHubApp } from '../../utils/all-records-transformer';
import { useTranslation } from 'react-i18next';

interface FolderDetailsSidebarProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  tableData: KnowledgeHubApiResponse | null;
  /** Show this item (a row's Details) instead of the folder being viewed. */
  node?: KnowledgeHubNode | null;
}

interface DetailRowProps {
  label: string;
  value: string | string[] | null | undefined;
}

function DetailRow({ label, value }: DetailRowProps) {
  if (!value || (Array.isArray(value) && value.length === 0)) {
    return null;
  }

  const displayValue = Array.isArray(value) ? value.join(', ') : value;

  return (
    <Box
      style={{
        // Translucent so the panel's frost shows through the cards
        background: 'var(--olive-a2)',
        border: '1px solid var(--olive-3)',
        borderRadius: 'var(--radius-1)',
        padding: 'var(--space-4)',
        display: 'flex',
        flexDirection: 'column',
        gap: 'var(--space-2)',
      }}
    >
      <Text size="1" weight="medium" style={{ color: 'var(--slate-11)' }}>
        {label}
      </Text>
      <Text size="3" weight="medium" style={{ color: 'var(--slate-12)' }}>
        {displayValue}
      </Text>
    </Box>
  );
}

function formatNodeType(nodeType: string, node?: { connector?: string; subType?: string } | null): string {
  switch (nodeType) {
    case 'kb': return 'Collection';
    case 'folder': return 'Folder';
    case 'recordGroup': return 'Record Group';
    case 'app': return node && isKbCollectionsHubApp(node) ? 'Collection' : 'Connector';
    default: return nodeType;
  }
}

function formatTimestamp(timestamp: number | undefined): string | undefined {
  if (!timestamp) return undefined;
  const date = new Date(timestamp);
  const pad = (n: number) => n.toString().padStart(2, '0');
  return `${pad(date.getMonth() + 1)}/${pad(date.getDate())}/${date.getFullYear()}, ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

export function FolderDetailsSidebar({ open, onOpenChange, tableData, node }: FolderDetailsSidebarProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  // A row's own details, or else the folder being viewed
  const currentNode = node ?? tableData?.currentNode;
  const breadcrumbs = tableData?.breadcrumbs;
  const permissions = node ? { role: node.permission?.role } : tableData?.permissions;
  const counts = node ? undefined : tableData?.counts;

  const originName = node
    ? node.connector || node.origin
    : breadcrumbs && breadcrumbs.length > 0 ? breadcrumbs[0].name : undefined;
  // The root app's subType names the connector ("Confluence", "KB"), which picks the same icon as the hub rows.
  const rootApp = breadcrumbs?.[0]?.nodeType === 'app' ? breadcrumbs[0] : undefined;
  const totalItems = counts?.total != null ? counts.total.toString() : undefined;

  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Content
        className="side-panel-slide"
        style={{
          ...sidePanelFrame(isMobile),
          padding: 0,
          margin: 0,
          backgroundColor: 'var(--frost-bg)',
          border: '1px solid var(--olive-3)',
          borderRadius: isMobile ? 0 : 'var(--radius-2)',
          backdropFilter: 'var(--frost-filter)',
          boxShadow: '0 20px 48px 0 rgba(0, 0, 0, 0.25)',
          overflow: 'hidden',
          display: 'flex',
          flexDirection: 'column',
          transform: 'none',
        }}
      >
        <VisuallyHidden>
          <Dialog.Title>{currentNode?.name || t('dialog.folderDetails')}</Dialog.Title>
        </VisuallyHidden>

        {/* Header */}
        <Flex
          align="center"
          justify="between"
          style={{
            padding: '8px 8px 8px 16px',
            borderBottom: '1px solid var(--olive-3)',
          }}
        >
          <Flex align="center" gap="2" style={{ flex: 1, minWidth: 0 }}>
            <KbNodeNameIcon
              isKnowledgeHub
              nodeType={(currentNode?.nodeType || 'folder') as NodeType}
              connector={node ? node.connector : rootApp?.subType}
              subType={currentNode?.subType}
              name={currentNode?.name}
              size={24}
            />
            <Text
              size="2"
              weight="medium"
              style={{
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
                color: 'var(--slate-12)',
              }}
            >
              {currentNode?.name || 'Folder'}
            </Text>
          </Flex>

          <Flex align="center" gap="1">
            <IconButton
              aria-label={t('common.close')}
              variant="ghost"
              // Radix ghost buttons pull out by their padding; keep the header's own inset
              style={{ margin: 0 }}
              color="gray"
              size="2"
              onClick={() => onOpenChange(false)}
            >
              <MaterialIcon name="close" size={16} color="var(--slate-11)" />
            </IconButton>
          </Flex>
        </Flex>

        {/* Content */}
        <Box
          className="no-scrollbar"
          style={{
            flex: 1,
            overflow: 'auto',
            padding: 'var(--space-4)',
          }}
        >
          {!currentNode ? (
            <Flex
              align="center"
              justify="center"
              style={{
                height: '100%',
                padding: 'var(--space-6)',
              }}
            >
              <Text size="2" style={{ color: 'var(--olive-a11)' }}>
                No folder details available
              </Text>
            </Flex>
          ) : (
            <Flex direction="column" gap="5">
              {/* Metadata Section */}
              <Flex direction="column" gap="2">
                <Text size="3" weight="medium" style={{ color: 'var(--slate-12)' }}>
                  Metadata
                </Text>

                <Flex direction="column" gap="2">
                  <DetailRow label="Name" value={currentNode.name} />
                  <DetailRow label="Record Type" value={formatNodeType(currentNode.nodeType, currentNode)} />
                  <DetailRow label="Origin" value={originName} />
                  <DetailRow label="Indexing Status" value={currentNode.indexingStatus} />
                  <DetailRow label="Total items" value={totalItems} />
                  <DetailRow label="Version" value={'version' in currentNode ? currentNode.version?.toString() : undefined} />
                  <DetailRow label="Created At" value={formatTimestamp(currentNode.createdAt)} />
                  <DetailRow label="Updated At" value={formatTimestamp(currentNode.updatedAt)} />
                  <DetailRow label="Permissions" value={permissions?.role} />
                </Flex>
              </Flex>
            </Flex>
          )}
        </Box>
      </Dialog.Content>
    </Dialog.Root>
  );
}
