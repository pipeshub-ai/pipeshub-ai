'use client';

import { useTranslation } from 'react-i18next';

import { Flex, Text, Box, Link } from '@radix-ui/themes';
import { formatDate } from '@/lib/utils/formatters';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { GRAPH_EXPLORER_ACTIVE } from '@/app/(main)/graph/active';
import { selectKnowledgeGraphEnabled, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import type { RecordDetailsResponse } from '@/app/(main)/knowledge-base/types';

interface FileDetailsTabProps {
  recordDetails: RecordDetailsResponse | null;
}

interface DetailRowProps {
  label: string;
  value: string | string[] | null | undefined;
}

interface LinkRowProps {
  label: string;
  href: string | null | undefined;
}

function DetailRow({ label, value }: DetailRowProps) {
  if (!value || (Array.isArray(value) && value.length === 0)) {
    return null;
  }

  const displayValue = Array.isArray(value) ? value.join(', ') : value;

  return (
    <Box
      style={{
        backgroundColor: 'var(--olive-2)',
        border: '1px solid var(--olive-3)',
        borderRadius: 'var(--radius-2)',
        padding: 'var(--space-4)',
        display: 'flex',
        flexDirection: 'column',
        gap: 'var(--space-1)',
      }}
    >
      <Text size="1" weight="medium" style={{ color: 'var(--olive-11)' }}>
        {label}
      </Text>
      <Text size="3" style={{ color: 'var(--olive-12)', wordBreak: 'break-all' }}>
        {displayValue}
      </Text>
    </Box>
  );
}

function LinkRow({ label, href }: LinkRowProps) {
  const { t } = useTranslation();
  if (!href) return null;

  return (
    <Box
      style={{
        backgroundColor: 'var(--olive-2)',
        border: '1px solid var(--olive-3)',
        borderRadius: 'var(--radius-2)',
        padding: 'var(--space-4)',
        display: 'flex',
        flexDirection: 'column',
        gap: 'var(--space-1)',
      }}
    >
      <Text size="1" weight="medium" style={{ color: 'var(--olive-11)' }}>
        {label}
      </Text>
      <Flex align="center" gap="1">
        <a
          href={href}
          target="_blank"
          rel="noopener noreferrer"
          style={{
            color: 'var(--accent-11)',
            textDecoration: 'none',
            fontSize: 'var(--font-size-3)',
            wordBreak: 'break-all',
            flex: 1,
          }}
          onMouseEnter={(e) => { (e.currentTarget as HTMLElement).style.textDecoration = 'underline'; }}
          onMouseLeave={(e) => { (e.currentTarget as HTMLElement).style.textDecoration = 'none'; }}
        >
          {href}
        </a>
        <a
          href={href}
          target="_blank"
          rel="noopener noreferrer"
          aria-label={t('filePreview.openWebUrl')}
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            justifyContent: 'center',
            flexShrink: 0,
            color: 'var(--accent-11)',
            lineHeight: 0,
          }}
        >
          <MaterialIcon name="open_in_new" size={14} color="var(--accent-11)" />
        </a>
      </Flex>
    </Box>
  );
}

export function FileDetailsTab({ recordDetails }: FileDetailsTabProps) {
  const { t } = useTranslation();
  const graphEnabled = useFeatureFlagsStore(selectKnowledgeGraphEnabled) && GRAPH_EXPLORER_ACTIVE;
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
      className="file-preview-scroll-area"
    >
      {/* Metadata Section */}
      <Flex direction="column" gap="2">
        <Text size="3" weight="medium" style={{ color: 'var(--olive-12)' }}>
          {t('filePreview.metadata')}
        </Text>
        
        <Flex direction="column" gap="2">
          {record.origin !== 'UPLOAD' && !record.hideWeburl && (
            <LinkRow label={t('filePreview.webUrl')} href={record.webUrl || record.fileRecord?.webUrl} />
          )}
          <DetailRow label={t('recordView.labels.name')} value={record.recordName} />
          <DetailRow label={t('recordView.labels.recordId')} value={record.id} />
          <DetailRow label={t('recordView.labels.recordType')} value={t(`recordView.labels.recordTypes.${record.recordType}`, { defaultValue: record.recordType })} />
          <DetailRow label={t('recordView.labels.origin')} value={record.origin} />
          <DetailRow label={t('recordView.labels.indexingStatus')} value={record.indexingStatus} />
          <DetailRow label={t('recordView.labels.version')} value={record.version?.toString()} />
          <DetailRow label={t('recordView.labels.createdAt')} value={createdDate} />
          <DetailRow label={t('recordView.labels.updatedAt')} value={updatedDate} />
          <DetailRow label={t('recordView.labels.collection')} value={knowledgeBase?.name} />
          <DetailRow label={t('recordView.labels.permissions')} value={permissions?.[0]?.relationship || t('recordView.permissionOwner')} />
        </Flex>

        {graphEnabled && record.id ? (
          <Link href={`/graph/?tab=knowledge&node=${encodeURIComponent(`record:${record.id}`)}`} size="2">
            {t('graph.knowledge.open')}
          </Link>
        ) : null}
      </Flex>

      {/* Record Information Section */}
      {/* <Flex direction="column" gap="2">
        <Text size="3" weight="medium" style={{ color: 'var(--olive-12)' }}>
          Record Information
        </Text>
        
        <Flex direction="column" gap="2">
          <DetailRow label="Name" value={record.recordName} />
          <DetailRow label="Record Type" value={record.recordType} />
          <DetailRow label="Origin" value={record.origin} />
          <DetailRow label="Indexing Status" value={record.indexingStatus} />
          <DetailRow label="Version" value={record.version?.toString()} />
          <DetailRow label="Created At" value={createdDate} />
          <DetailRow label="Updated At" value={updatedDate} />
          <DetailRow label="Knowledge Base" value={knowledgeBase?.name} />
          <DetailRow label="Permissions" value={permissions?.[0]?.relationship || 'Owner'} />
        </Flex>
      </Flex> */}
    </Flex>
  );
}
