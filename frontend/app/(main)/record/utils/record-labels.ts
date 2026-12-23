/** The words for the raw values a record carries. */

export function permissionLabel(
  relationship: string | undefined,
  t: (key: string) => string,
): string {
  switch (relationship) {
    case 'OWNER':
      return t('recordView.permissionOwner');
    case 'READER':
      return t('recordView.permissionReader');
    case 'WRITER':
      return t('recordView.permissionWriter');
    default:
      return relationship || t('recordView.permissionOwner');
  }
}

const INDEXING_STATUS_KEYS: Record<string, string> = {
  COMPLETED: 'kb.indexingStatus.completed',
  IN_PROGRESS: 'kb.indexingStatus.inProgress',
  FAILED: 'kb.indexingStatus.failed',
  FILE_TYPE_NOT_SUPPORTED: 'kb.indexingStatus.fileTypeNotSupported',
  NOT_STARTED: 'kb.indexingStatus.notStarted',
  QUEUED: 'kb.indexingStatus.queued',
  AUTO_INDEX_OFF: 'kb.indexingStatus.manualIndexing',
  EMPTY: 'kb.indexingStatus.empty',
  PAUSED: 'kb.indexingStatus.paused',
  ENABLE_MULTIMODAL_MODELS: 'kb.indexingStatus.needsMultimodalModel',
  SKIPPED: 'kb.indexingStatus.skipped',
  PASSWORD_PROTECTED: 'kb.indexingStatus.passwordProtected',
};

/** The translated status, or an unknown one in sentence case ("SOME_STATE" → "Some state"). */
export function indexingStatusLabel(status: string | undefined, t: (key: string) => string): string {
  if (!status) return '—';
  const key = INDEXING_STATUS_KEYS[status];
  if (key) return t(key);
  const words = status.replace(/_/g, ' ').toLowerCase();
  return words.charAt(0).toUpperCase() + words.slice(1);
}
