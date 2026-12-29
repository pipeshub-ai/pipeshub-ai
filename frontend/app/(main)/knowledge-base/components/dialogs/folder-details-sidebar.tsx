'use client';

import { Flex, Text } from '@radix-ui/themes';
import { EmptyState } from '@/app/components/ui/empty-state';
import { WorkspaceRightPanel } from '@/app/(main)/workspace/components/workspace-right-panel';
import { KbNodeNameIcon } from '../../utils/kb-node-name-icon';
import type { NodeType } from '../../types';
import type { KnowledgeHubApiResponse, KnowledgeHubNode } from '../../types';
import { isKbCollectionsHubApp } from '../../utils/all-records-transformer';
import { useTranslation } from 'react-i18next';
import { DetailList, DetailRow } from '@/app/components/data-display/detail-list';
import { formatCappedCount } from '@/app/components/data-display/capped-count';
import { indexingStatusLabel, permissionLabel } from '@/app/(main)/record/utils/record-labels';
import { formatDateTime } from '@/lib/utils/formatters';

interface FolderDetailsSidebarProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  tableData: KnowledgeHubApiResponse | null;
  /** Show this item (a row's Details) instead of the folder being viewed. */
  node?: KnowledgeHubNode | null;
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

/** The API's names for "in a collection", as opposed to a connector's name. */
const COLLECTION_ORIGINS = new Set(['KB', 'COLLECTION', 'UPLOAD']);

export function FolderDetailsSidebar({ open, onOpenChange, tableData, node }: FolderDetailsSidebarProps) {
  const { t } = useTranslation();
  // A row's own details, or else the folder being viewed
  const currentNode = node ?? tableData?.currentNode;
  const breadcrumbs = tableData?.breadcrumbs;
  const permissions = node ? { role: node.permission?.role } : tableData?.permissions;
  const listed = node ? undefined : tableData?.pagination;

  const nodeType = currentNode ? formatNodeType(currentNode.nodeType, currentNode) : undefined;
  const rawOrigin = node ? node.connector || node.origin : breadcrumbs?.[0]?.name;
  const originName = rawOrigin && COLLECTION_ORIGINS.has(rawOrigin) ? t('recordView.labels.collection') : rawOrigin;
  // The root app's subType names the connector ("Confluence", "KB"), which picks the same icon as the hub rows.
  const rootApp = breadcrumbs?.[0]?.nodeType === 'app' ? breadcrumbs[0] : undefined;
  const totalItems = listed && (listed.totalCapped ? `${formatCappedCount(listed.totalItems)}+` : listed.totalItems.toString());

  return (
    <WorkspaceRightPanel
      open={open}
      onOpenChange={onOpenChange}
      hideFooter
      title={currentNode?.name || t('dialog.folderDetails')}
      icon={
        <KbNodeNameIcon
          isKnowledgeHub
          nodeType={(currentNode?.nodeType || 'folder') as NodeType}
          connector={node ? node.connector : rootApp?.subType}
          subType={currentNode?.subType}
          name={currentNode?.name}
          size={24}
        />
      }
    >
      {currentNode ? (
        <Flex direction="column" gap="2">
          <Text size="3" weight="medium" style={{ color: 'var(--text-primary)' }}>
            {t('filePreview.metadata')}
          </Text>
          <DetailList>
            <DetailRow label={t('recordView.labels.name')} value={currentNode.name} />
            <DetailRow label={t('recordView.labels.recordType')} value={nodeType} />
            {/* A collection's origin would only say "Collection" again. */}
            {originName !== nodeType && <DetailRow label={t('recordView.labels.origin')} value={originName} />}
            <DetailRow
              label={t('recordView.labels.indexingStatus')}
              value={currentNode.indexingStatus && indexingStatusLabel(currentNode.indexingStatus, t)}
            />
            <DetailRow label="Total items" value={totalItems} />
            <DetailRow label={t('recordView.labels.version')} value={'version' in currentNode ? currentNode.version?.toString() : undefined} />
            <DetailRow label={t('recordView.labels.createdAt')} value={currentNode.createdAt && formatDateTime(currentNode.createdAt)} />
            <DetailRow label={t('recordView.labels.updatedAt')} value={currentNode.updatedAt && formatDateTime(currentNode.updatedAt)} />
            <DetailRow label={t('recordView.labels.permissions')} value={permissions?.role && permissionLabel(permissions.role, t)} />
          </DetailList>
        </Flex>
      ) : (
        <EmptyState title="No folder details available" />
      )}
    </WorkspaceRightPanel>
  );
}
