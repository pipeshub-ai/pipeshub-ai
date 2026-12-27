'use client';

import { useTranslation } from 'react-i18next';

import { Flex, Link, Text } from '@radix-ui/themes';
import { DetailList, DetailRow } from '@/app/components/data-display/detail-list';
import { indexingStatusLabel, permissionLabel } from '@/app/(main)/record/utils/record-labels';
import { formatDate } from '@/lib/utils/formatters';
import { safeRecordUrl } from '@/lib/utils/safe-record-url';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { OpenInGraphLink } from './open-in-graph-link';
import type { RecordDetailsResponse } from '@/app/(main)/knowledge-base/types';

interface FileDetailsTabProps {
  recordDetails: RecordDetailsResponse | null;
}

interface LinkRowProps {
  label: string;
  href: string | null | undefined;
}

function LinkRow({ label, href: raw }: LinkRowProps) {
  const href = safeRecordUrl(raw);
  if (!href) return null;

  return (
    <DetailRow
      label={label}
      value={
        <Link href={href} target="_blank" rel="noopener noreferrer">
          {href} <MaterialIcon name="open_in_new" size={14} color="currentColor" style={{ verticalAlign: 'text-bottom' }} />
        </Link>
      }
    />
  );
}

export function FileDetailsTab({ recordDetails }: FileDetailsTabProps) {
  const { t } = useTranslation();
  if (!recordDetails) {
    return (
      <Flex
        align="center"
        justify="center"
        style={{
          height: '100%',
          padding: 'var(--space-6)',
        }}
      >
        <Text size="2" style={{ color: 'var(--olive-a11)' }}>
          {t('filePreview.noDetails')}
        </Text>
      </Flex>
    );
  }

  const { record, knowledgeBase, folder: _folder, metadata, permissions } = recordDetails;

  // Extract department names
  const _departments = metadata.departments.map(d => d.name).filter(Boolean);
  
  // Extract category names
  const _categories = metadata.categories.map(c => c.name).filter(Boolean);
  
  // Extract topic names
  const _topics = metadata.topics.map(t => t.name).filter(Boolean);
  
  // Format timestamps to date strings
  const createdDate = record.createdAtTimestamp 
    ? formatDate(new Date(record.createdAtTimestamp).toISOString()) 
    : undefined;
  const updatedDate = record.updatedAtTimestamp 
    ? formatDate(new Date(record.updatedAtTimestamp).toISOString()) 
    : undefined;

  return (
    <Flex
      direction="column"
      gap="5"
      style={{
        height: '100%',
        overflowY: 'auto',
      }}
      className="file-preview-scroll-area keep-scrollbar"
    >
      {/* Metadata Section */}
      <Flex direction="column" gap="2">
        <Text size="3" weight="medium" style={{ color: 'var(--olive-12)' }}>
          {t('filePreview.metadata')}
        </Text>
        
        <DetailList>
          {record.origin !== 'UPLOAD' && !record.hideWeburl && (
            <LinkRow label={t('filePreview.webUrl')} href={record.webUrl || record.fileRecord?.webUrl} />
          )}
          <DetailRow label={t('recordView.labels.name')} value={record.recordName} />
          <DetailRow label={t('recordView.labels.recordId')} value={record.id} />
          <DetailRow label={t('recordView.labels.recordType')} value={t(`recordView.labels.recordTypes.${record.recordType}`, { defaultValue: record.recordType })} />
          <DetailRow label={t('recordView.labels.origin')} value={
              record.origin === 'CONNECTOR'
                ? t('recordView.labels.originConnector')
                : record.origin === 'UPLOAD'
                  ? t('recordView.labels.originUpload')
                  : record.origin
            } />
          <DetailRow label={t('recordView.labels.indexingStatus')} value={record.indexingStatus && indexingStatusLabel(record.indexingStatus, t)} />
          <DetailRow label={t('recordView.labels.version')} value={record.version?.toString()} />
          <DetailRow label={t('recordView.labels.createdAt')} value={createdDate} />
          <DetailRow label={t('recordView.labels.updatedAt')} value={updatedDate} />
          <DetailRow label={t('recordView.labels.collection')} value={knowledgeBase?.name} />
          <DetailRow label={t('recordView.labels.permissions')} value={permissionLabel(permissions?.[0]?.relationship, t)} />
        </DetailList>

        <OpenInGraphLink recordId={record.id} />
      </Flex>
    </Flex>
  );
}
