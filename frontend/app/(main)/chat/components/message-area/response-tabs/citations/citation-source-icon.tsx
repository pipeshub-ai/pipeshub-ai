'use client';

import { ConnectorIcon } from '@/app/components/ui/ConnectorIcon';
import { FileIcon } from '@/app/components/ui/file-icon';
import type { CitationData } from './types';

/** Collections and chat uploads: the source names no app, so the file's own type is the icon worth showing. */
const OWN_FILES = /^(kb|knowledge[-_ ]?base|uploads?|attachments?)?$/i;

/** A cited record's icon: its app's mark, or for an uploaded or Collections file, its file type (PDF, MD, PNG). */
export function CitationSourceIcon({
  citation,
  size,
}: {
  citation: Pick<CitationData, 'connector' | 'extension' | 'mimeType' | 'recordName'>;
  size: number;
}) {
  const connector = (citation.connector || '').trim();
  if (OWN_FILES.test(connector) && (citation.extension || citation.mimeType || citation.recordName?.includes('.'))) {
    return (
      <FileIcon
        extension={citation.extension || undefined}
        mimeType={citation.mimeType || undefined}
        filename={citation.recordName}
        size={size}
        fallbackIcon="description"
      />
    );
  }
  return <ConnectorIcon type={connector} size={size} />;
}
