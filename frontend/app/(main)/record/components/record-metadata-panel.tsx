'use client';

import { Fragment, type CSSProperties } from 'react';
import { Box, Flex, Grid, Tabs, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { indexingReasonFor } from '@/app/(main)/knowledge-base/utils/indexing-reason';
import { useIndexingReasonReader } from '@/app/(main)/knowledge-base/hooks/use-indexing-reason-reader';
import { formatDate } from '@/lib/utils/formatters';
import { formatFileSize } from '@/app/components/file-preview/utils';
import { OpenInGraphLink } from '@/app/components/file-preview/open-in-graph-link';
import { DetailList, DetailRow } from '@/app/components/data-display/detail-list';
import { NameBadges } from '@/app/components/data-display/name-badges';
import { Badge } from '@/app/components/ui/badge';
import type { Tone } from '@/app/components/ui/design-config';
import { EmptyState } from '@/app/components/ui/empty-state';
import { IconButton } from '@/app/components/ui/icon-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ConnectorIcon, resolveConnectorType } from '@/app/components/ui/ConnectorIcon';
import type { RecordDetailsResponse } from '@/app/(main)/knowledge-base/types';
import { buildStageTrackSteps } from './stage-track-steps';
import { indexingStatusHint } from './indexing-reason-hint';
import { indexingStatusLabel, permissionLabel } from '../utils/record-labels';
import { useRecordDetailsExtras } from '@/config';
import { AnimatedTabsList } from '@/app/components/ui/animated-tabs-list';

interface RecordMetadataPanelProps {
  recordDetails: RecordDetailsResponse;
}

function formatTimestamp(ts: number | undefined | null): string | undefined {
  if (ts === undefined || ts === null || Number.isNaN(ts)) return undefined;
  return formatDate(ts);
}

function readString(obj: Record<string, unknown> | null | undefined, key: string): string | undefined {
  if (!obj) return undefined;
  const v = obj[key];
  return typeof v === 'string' ? v : undefined;
}

function readStringArray(
  obj: Record<string, unknown> | null | undefined,
  key: string,
): string[] | undefined {
  if (!obj) return undefined;
  const v = obj[key];
  if (!Array.isArray(v)) return undefined;
  const out = v.filter((x): x is string => typeof x === 'string');
  return out.length ? out : undefined;
}

function hasValidNames(items: Array<{ id: string; name: string }> | undefined): boolean {
  return Boolean(items?.some((item) => item?.name?.trim()));
}

function humanizeMetadataKey(key: string): string {
  const spaced = key.replace(/([a-z])(\d+)$/, '$1 $2');
  const words = spaced.replace(/([a-z])([A-Z])/g, '$1 $2');
  return words.charAt(0).toUpperCase() + words.slice(1);
}

const STATUS_TONES: Record<string, Tone> = {
  COMPLETED: 'success',
  IN_PROGRESS: 'info',
  QUEUED: 'info',
  FAILED: 'danger',
  FILE_TYPE_NOT_SUPPORTED: 'warning',
  PASSWORD_PROTECTED: 'warning',
};

function IndexingStatusBadge({ status }: { status: string | undefined }) {
  const { t } = useTranslation();
  return <Badge tone={STATUS_TONES[status ?? ''] ?? 'neutral'}>{indexingStatusLabel(status, t)}</Badge>;
}

function ReasonHintButton({ content, ariaLabel }: { content: string; ariaLabel: string }) {
  // The negative margin keeps a row with a hint as tall as the rows around it.
  return <IconButton type="button" icon="info" aria-label={ariaLabel} tooltip={content} style={{ margin: 'calc(var(--space-1) * -1) 0' }} />;
}

function isMailRecordType(recordType: string): boolean {
  return recordType === 'EMAIL' || recordType === 'MAIL' || recordType === 'GROUP_MAIL';
}

function formatDisplayType(
  record: RecordDetailsResponse['record'],
  t: (key: string, options?: { defaultValue?: string }) => string,
): string {
  const key = `recordView.labels.recordTypes.${record.recordType}`;
  const translated = t(key, { defaultValue: record.recordType });
  return translated === key ? record.recordType : translated;
}

function formatFileSizeDisplay(record: RecordDetailsResponse['record']): string | undefined {
  if (record.recordType !== 'FILE') return undefined;
  const raw = record.sizeInBytes ?? record.fileRecord?.sizeInBytes;
  if (raw === undefined || raw === null || Number.isNaN(raw) || raw < 0) return undefined;
  return formatFileSize(raw);
}

function primaryDocumentLabel(
  record: RecordDetailsResponse['record'],
  t: (key: string) => string,
): string {
  if (isMailRecordType(record.recordType)) return t('recordView.labels.mailSubject');
  if (record.recordType === 'TICKET') return t('recordView.labels.ticketSummary');
  return t('recordView.labels.fileName');
}

function primaryDocumentValue(record: RecordDetailsResponse['record']): string | undefined {
  if (record.recordType === 'FILE' && record.fileRecord?.name?.trim()) {
    return record.fileRecord.name.trim();
  }
  if (isMailRecordType(record.recordType)) {
    const subj = readString(record.mailRecord, 'subject')?.trim();
    return subj || record.recordName?.trim();
  }
  if (record.recordType === 'TICKET') {
    const name = readString(record.ticketRecord, 'name')?.trim();
    return name || record.recordName?.trim();
  }
  return record.recordName?.trim();
}

function originDisplay(record: RecordDetailsResponse['record'], t: (key: string) => string): string {
  if (record.origin === 'CONNECTOR') return t('recordView.labels.originConnector');
  return t('recordView.labels.originUpload');
}

function MetadataSection({ title, items }: { title: string; items: Array<{ id: string; name: string }> }) {
  return (
    <Flex direction="column" gap="2" minWidth="0">
      <Text size="2" weight="medium" style={{ color: 'var(--text-secondary)' }}>
        {title}
      </Text>
      <NameBadges names={items.map((item) => item?.name?.trim()).filter(Boolean)} />
    </Flex>
  );
}

function StageTrack({
  record,
  stageStates,
}: {
  record: RecordDetailsResponse['record'];
  stageStates: RecordDetailsResponse['stageStates'];
}) {
  const { t } = useTranslation();
  const steps = buildStageTrackSteps(record, stageStates, t);

  return (
    <Grid columns="max-content minmax(0, 1fr)" gapX="3" gapY="1" align="center">
      {steps.map((step) => (
        <Fragment key={step.key}>
          <Text size="1" style={{ color: 'var(--text-secondary)' }}>
            {step.label}
          </Text>
          <Flex align="center" gap="1">
            <IndexingStatusBadge status={step.status || 'NOT_STARTED'} />
            {step.hint ? <ReasonHintButton content={step.hint} ariaLabel={t('recordView.stageDetailsAria')} /> : null}
          </Flex>
        </Fragment>
      ))}
    </Grid>
  );
}

/** Scroll + padding on tab body. Tabs.Content is the scroll host; inner Flex owns column layout. */
const RECORD_METADATA_TAB_CONTENT_STYLE: CSSProperties = {
  flex: 1,
  minHeight: 0,
  marginTop: 0,
  overflowY: 'auto',
  overscrollBehavior: 'contain',
  scrollbarGutter: 'stable',
  padding: 'var(--space-4)',
};

export function RecordMetadataPanel({ recordDetails }: RecordMetadataPanelProps) {
  const { t } = useTranslation();
  const { record, knowledgeBase, folder, permissions, metadata } = recordDetails;
  const extras = useRecordDetailsExtras(recordDetails);

  const createdDate = formatTimestamp(
    record.sourceCreatedAtTimestamp ?? record.createdAtTimestamp,
  );
  const updatedDate = formatTimestamp(
    record.sourceLastModifiedTimestamp ?? record.updatedAtTimestamp,
  );

  const versionDate =
    typeof record.sourceVersionTimestamp === 'number' && record.sourceVersionTimestamp > 0
      ? formatTimestamp(record.sourceVersionTimestamp)
      : undefined;
  // Shown as the stated day string: parsing it as a Date would shift it for viewers west of UTC.
  const documentDate = record.statedDocumentDate?.trim()
    ? `${record.statedDocumentDate.trim()} (${t(
        record.statedDocumentDateVia === 'app' ? 'recordView.labels.statedByApp' : 'recordView.labels.statedByUser',
      )})`
    : undefined;

  const statusHint = indexingStatusHint(record);
  const reasonReader = useIndexingReasonReader(record.uploadedBy, statusHint?.kind === 'reason' ? statusHint.content : null);
  const isAttachment = record.connectorName?.toUpperCase() === 'ATTACHMENTS';
  const connectorIconType = resolveConnectorType(record.connectorId || 'generic');

  const fileSizeDisplay = formatFileSizeDisplay(record);
  const typeDisplay = formatDisplayType(record, t);
  const primaryLabel = primaryDocumentLabel(record, t);
  const primaryValue = primaryDocumentValue(record);
  const originText = originDisplay(record, t);

  const mailFrom = readString(record.mailRecord, 'from');
  const mailToRaw = record.mailRecord?.to;
  const mailTo =
    typeof mailToRaw === 'string'
      ? mailToRaw
      : Array.isArray(mailToRaw)
        ? mailToRaw.filter((x): x is string => typeof x === 'string').join(', ')
        : undefined;
  const mailCc = readStringArray(record.mailRecord, 'cc')?.join(', ');
  const mailLabels = readStringArray(record.mailRecord, 'labelIds');
  const mailDate = readString(record.mailRecord, 'date');

  const hasRecordInformation =
    Object.values(metadata ?? {}).some(hasValidNames) ||
    (isMailRecordType(record.recordType) &&
      ((mailLabels?.length ?? 0) > 0 || Boolean(mailDate || mailFrom || mailTo || mailCc))) ||
    (record.recordType === 'TICKET' &&
      Boolean(readString(record.ticketRecord, 'description')?.trim()));

  return (
    <Flex
      direction="column"
      style={{
        height: '100%',
        width: '100%',
        minHeight: 0,
        backgroundColor: 'var(--color-panel)',
      }}
    >
      <Tabs.Root
        defaultValue="document-details"
        style={{ display: 'flex', flexDirection: 'column', flex: 1, minHeight: 0, width: '100%' }}
      >
        <Box
          style={{
            position: 'sticky',
            top: 0,
            zIndex: 1,
            backgroundColor: 'var(--color-panel)',
            flexShrink: 0,
          }}
        >
          <AnimatedTabsList
            style={{
              width: '100%',
              minWidth: 0,
              borderBottom: '1px solid var(--border-subtle)',
              marginBottom: 'var(--space-3)',
              overflowX: 'auto',
              overscrollBehaviorX: 'contain',
            }}
          >
            <Tabs.Trigger value="document-details" style={{ flexShrink: 0 }}>
              {t('recordView.tabDocumentDetails')}
            </Tabs.Trigger>
            <Tabs.Trigger value="record-information" style={{ flexShrink: 0 }}>
              {t('recordView.tabRecordInformation')}
            </Tabs.Trigger>
          </AnimatedTabsList>
        </Box>

        <Tabs.Content value="document-details" style={RECORD_METADATA_TAB_CONTENT_STYLE}>
          <Flex direction="column" gap="4" style={{ minWidth: 0 }}>

            <Text size="2" weight="medium" style={{ color: 'var(--text-secondary)' }}>
              {t('recordView.sections.documentFields')}
            </Text>
            <DetailList>
              <DetailRow label={primaryLabel} value={primaryValue ?? '—'} />
              <DetailRow label={t('recordView.labels.recordType')} value={typeDisplay} />
              <DetailRow label={t('recordView.labels.recordId')} value={record.id} />
              <DetailRow
                label={t('recordView.labels.indexingStatus')}
                value={
                  <Flex direction="column" gap="1">
                    <Flex align="center" gap="1">
                      <IndexingStatusBadge status={record.indexingStatus} />
                      {statusHint?.kind === 'note' ? (
                        <ReasonHintButton content={statusHint.content} ariaLabel={t('recordView.indexingNoteAria')} />
                      ) : null}
                    </Flex>
                    {/* Why the file is not indexed is the first thing a reader needs here, so it is shown, not hidden behind an icon. */}
                    {statusHint?.kind === 'reason' ? (
                      <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                        {indexingReasonFor(statusHint.content, t, reasonReader)}
                      </Text>
                    ) : null}
                  </Flex>
                }
              />
              <DetailRow
                label={t('recordView.stageTrackLabel')}
                value={<StageTrack record={record} stageStates={recordDetails.stageStates} />}
              />
              <DetailRow label={t('recordView.labels.fileSize')} value={fileSizeDisplay} />
              <DetailRow label={t('recordView.labels.folder')} value={folder?.name} />
              <DetailRow label={t('recordView.labels.collection')} value={knowledgeBase?.name} />
            </DetailList>

            {extras}

            <DetailList>
              <DetailRow
                label={t('recordView.labels.permissions')}
                value={
                  permissions?.length ? (
                    <NameBadges names={permissions.map((p) => permissionLabel(p.relationship, t))} />
                  ) : (
                    t('recordView.labels.noPermissions')
                  )
                }
              />
              <DetailRow
                label={t('recordView.labels.connector')}
                value={
                  <Flex align="center" gap="2">
                    {record.origin === 'CONNECTOR' ? (
                      <ConnectorIcon type={connectorIconType} size={16} />
                    ) : (
                      <MaterialIcon name={isAttachment ? 'attach_file' : 'folder'} size={16} color="var(--accent-11)" />
                    )}
                    {record.origin === 'CONNECTOR'
                      ? record.connectorName?.trim() || t('recordView.externalSource')
                      : isAttachment
                        ? 'Chat Attachment'
                        : t('recordView.collectionUpload')}
                  </Flex>
                }
              />
              {record.origin === 'CONNECTOR' && (
                <DetailRow label={t('recordView.labels.connectorId')} value={record.connectorId} />
              )}
              <DetailRow label={t('recordView.labels.origin')} value={originText} />
              <DetailRow label={t('recordView.labels.version')} value={record.version?.toString()} />
              <DetailRow label={t('recordView.labels.createdAt')} value={createdDate} />
              <DetailRow label={t('recordView.labels.versionDate')} value={versionDate} />
              <DetailRow label={t('recordView.labels.updatedAt')} value={updatedDate} />
              <DetailRow label={t('recordView.labels.documentDate')} value={documentDate} />
            </DetailList>

            <OpenInGraphLink recordId={record.id} />
          </Flex>
        </Tabs.Content>

        <Tabs.Content value="record-information" style={RECORD_METADATA_TAB_CONTENT_STYLE}>
          <Flex direction="column" gap="4" style={{ minWidth: 0 }}>
            {isMailRecordType(record.recordType) && (mailFrom || mailTo || mailCc || mailLabels?.length || mailDate) ? (
              <DetailList>
                <DetailRow label={t('recordView.mail.from')} value={mailFrom} />
                <DetailRow label={t('recordView.mail.to')} value={mailTo} />
                <DetailRow label={t('recordView.mail.cc')} value={mailCc} />
                <DetailRow
                  label={t('recordView.mail.labels')}
                  value={mailLabels && <NameBadges names={mailLabels.map((label) => label.split('_').join(' '))} />}
                />
                <DetailRow label={t('recordView.mail.date')} value={mailDate} />
              </DetailList>
            ) : null}

            {record.recordType === 'TICKET' && readString(record.ticketRecord, 'description')?.trim() ? (
              <DetailList>
                <DetailRow
                  label={t('recordView.labels.ticketDescription')}
                  value={readString(record.ticketRecord, 'description')}
                />
              </DetailList>
            ) : null}

            {(Object.entries(metadata ?? {}) as [string, Array<{ id: string; name: string }>][])
              .filter(([, items]) => hasValidNames(items))
              .map(([key, items]) => (
                <MetadataSection key={key} title={humanizeMetadataKey(key)} items={items} />
              ))}

            {!hasRecordInformation ? (
              <EmptyState title={t('recordView.emptyState.noRecordMetadata')} />
            ) : null}
          </Flex>
        </Tabs.Content>
      </Tabs.Root>
    </Flex>
  );
}
