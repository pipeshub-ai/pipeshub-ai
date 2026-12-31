'use client';

import type {
  CitationData,
  CitationMaps,
  StreamingCitationData,
  ConnectorConfig,
  CitationOrigin,
} from './types';
import type { CitationApiResponse } from '@/chat/types';

// ---------------------------------------------------------------------------
// Connector configuration (delegates to centralized ConnectorIcon mapping)
// ---------------------------------------------------------------------------

import {
  getConnectorIconConfig,
  resolveConnectorType,
} from '@/app/components/ui/ConnectorIcon';
import { i18n } from '@/lib/i18n';
import { safeRecordUrl } from '@/lib/utils/safe-record-url';

/**
 * Backend page/paragraph arrays sometimes contain `null` entries (e.g. a
 * chunk that spans an unnumbered page). Drop them — along with any
 * non-numeric junk from malformed responses — so consumers never render a
 * location badge with no number in it, or crash trying to `.filter()` a
 * value that turned out not to be an array.
 */
function filterValidNumbers(values?: unknown): number[] | undefined {
  if (!Array.isArray(values)) return undefined;
  const filtered = values.filter(
    (v): v is number => typeof v === 'number' && !Number.isNaN(v),
  );
  return filtered.length > 0 ? filtered : undefined;
}

/** "SHAREPOINT ONLINE" → "Sharepoint Online" */
function titleCaseConnectorKey(connector: string): string {
  return connector.toLowerCase().replace(/\b\w/g, (c) => c.toUpperCase());
}

// Names the older, single knowledge-base app carried: not a collection a person named.
const GENERIC_COLLECTION_APP_NAMES = new Set(['knowledge base', 'kb', 'collections']);

function namedSource(instanceName: string | undefined, isCollections: boolean): string | undefined {
  const name = instanceName?.trim();
  if (!name) return undefined;
  if (isCollections && GENERIC_COLLECTION_APP_NAMES.has(name.toLowerCase())) return undefined;
  return name;
}

/**
 * Resolve connector key → display config. `instanceName` is the connector's own
 * name, stamped on citations by the backend; older citations lack it. Each
 * collection is its own app named after the collection, so it is named the same way.
 */
export function getConnectorConfig(connector: string, instanceName?: string): ConnectorConfig {
  const resolved = resolveConnectorType(connector);
  const iconConfig = getConnectorIconConfig(connector);
  const isCollections =
    resolved === 'kb' || resolved === 'knowledge-base';
  const isLocalFs = resolved === 'local-fs' || resolved === 'localfs';
  let label = connector ? titleCaseConnectorKey(connector) : i18n.t('filter.source');
  if (isCollections) label = i18n.t('nav.collections');
  if (isLocalFs) label = i18n.t('connectorTypes.localFs');
  if (resolved === 'repository') label = i18n.t('connectorTypes.repository');
  return {
    label,
    sourceLabel: namedSource(instanceName, isCollections) || label,
    icon: iconConfig.svg || '/icons/connectors/GDrive.svg',
  };
}

// ---------------------------------------------------------------------------
// Build citation maps from the *complete* response (CitationApiResponse[])
// ---------------------------------------------------------------------------

/**
 * A citation of a source the shared viewer cannot read now. It keeps its
 * `[N]` so the answer's markers still line up, and is left out of the
 * Sources list: there is no record to group it under.
 */
function unavailableCitation(citationId: string, chunkIndex: number, deleted = false): CitationData {
  return {
    ...(deleted && { deleted: true }),
    citationId,
    content: '',
    chunkIndex,
    recordId: '',
    recordName: '',
    connector: '',
    recordType: '',
    mimeType: '',
    extension: '',
    previewRenderable: false,
    hideWeburl: true,
    citationType: '',
    unavailable: true,
  };
}

/**
 * A citation of a chat message (`sourceKind: chat`) holds no text and names no record the viewer opens: until the
 * client resolves it to the message (CIT-6) it shows as unavailable, never as an empty record citation.
 */
function isChatCitation(metadata: unknown): boolean {
  const kind = (metadata as { sourceKind?: unknown } | null | undefined)?.sourceKind;
  return typeof kind === 'string' && kind.trim().toLowerCase() === 'chat';
}

export function buildCitationMapsFromApi(
  rawCitations: CitationApiResponse[]
): CitationMaps {
  const citations: Record<string, CitationData> = {};
  const sources: Record<string, string> = {};
  const sourcesOrder: string[] = [];
  const citationsOrder: Record<number, string> = {};

  for (const raw of rawCitations) {
    const citationId = raw.citationId;
    const data = raw.citationData;
    // A citation of a deleted record shows as unavailable too (its text and name are gone), labelled as deleted.
    const deleted = data?.metadata?.recordDeleted === true;
    if (data?.unavailable || deleted || isChatCitation(data?.metadata)) {
      if (typeof data.chunkIndex === 'number') {
        citations[citationId] = unavailableCitation(citationId, data.chunkIndex, deleted);
        citationsOrder[data.chunkIndex] = citationId;
      }
      continue;
    }
    if (!data) continue;

    const metadata = data.metadata;
    if (!metadata) continue;

    const normalized: CitationData = {
      citationId,
      content: data.content,
      blockType: metadata.blockType || undefined,
      chunkIndex: data.chunkIndex,
      recordId: metadata.recordId,
      recordName: metadata.recordName || 'Untitled Document',
      connector: metadata.connector || '',
      connectorId: metadata.connectorId || undefined,
      connectorInstanceName: metadata.connectorInstanceName || undefined,
      recordType: metadata.recordType || '',
      webUrl: metadata.webUrl,
      mimeType: metadata.mimeType || '',
      extension: metadata.extension || '',
      pageNum: filterValidNumbers(metadata.pageNum),
      blockNum: filterValidNumbers(metadata.blockNum),
      previewRenderable: metadata.previewRenderable ?? false,
      hideWeburl: (metadata as Record<string, unknown>).hideWeburl as boolean ?? false,
      citationType: data.citationType || '',
      origin: (metadata as Record<string, unknown>).origin as CitationOrigin | undefined,
      boundingBox: (metadata as Record<string, unknown>).bounding_box as Array<{ x: number; y: number }> | undefined,
      // Not data.updatedAt: that is when the answer was saved, not when the record last synced.
      updatedAt: metadata.updatedAt || undefined,
      ...provenanceOf(metadata),
      ...positionOf(metadata),
    };

    citations[citationId] = normalized;
    citationsOrder[data.chunkIndex] = citationId;

    if (!sources[metadata.recordId]) {
      sources[metadata.recordId] = citationId;
      sourcesOrder.push(metadata.recordId);
    }
  }

  return { citations, sources, sourcesOrder, citationsOrder };
}

// ---------------------------------------------------------------------------
// Build citation maps from *streaming* chunk citations
// ---------------------------------------------------------------------------

type ProvenanceKeys = 'sourceCreatedAtTimestamp' | 'sourceLastModifiedTimestamp' | 'location' | 'author' | 'lastModifiedBy';

const personOf = (value: unknown): CitationData['author'] => {
  const p = value as { id?: unknown; name?: unknown; isCurrentUser?: unknown } | null | undefined;
  if (!p || typeof p.id !== 'string' || !p.id || typeof p.name !== 'string' || !p.name) return null;
  return { id: p.id, name: p.name, isCurrentUser: p.isCurrentUser === true };
};
const epochOf = (value: unknown): number | null => (typeof value === 'number' && Number.isFinite(value) ? value : null);

/** Where in a spreadsheet or deck the citation is, when the server says: its sheet, or its slide. */
export function positionOf(metadata: unknown): Pick<CitationData, 'sheetName' | 'sheetNum' | 'slideNumber' | 'pageNum'> {
  const m = (metadata ?? {}) as Record<string, unknown>;
  const positive = (v: unknown) => (typeof v === 'number' && Number.isInteger(v) && v >= 1 ? v : undefined);
  const out: Pick<CitationData, 'sheetName' | 'sheetNum' | 'slideNumber' | 'pageNum'> = {};
  if (typeof m.sheetName === 'string' && m.sheetName) out.sheetName = m.sheetName;
  if (positive(m.sheetNum)) out.sheetNum = positive(m.sheetNum);
  const slide = positive(m.slideNumber);
  if (slide) {
    // A deck's page is its slide (its page in the converted PDF): every badge and the preview read the one number.
    out.slideNumber = slide;
    out.pageNum = [slide];
  }
  return out;
}

/** Source dates, folder trail and people, when the server sends them on a citation's metadata; null otherwise. */
export function provenanceOf(metadata: unknown): Pick<CitationData, ProvenanceKeys> {
  const m = (metadata ?? {}) as Record<string, unknown>;
  return {
    sourceCreatedAtTimestamp: epochOf(m.sourceCreatedAtTimestamp),
    sourceLastModifiedTimestamp: epochOf(m.sourceLastModifiedTimestamp),
    location: Array.isArray(m.location) ? m.location.filter((s): s is string => typeof s === 'string') : null,
    author: personOf(m.author),
    lastModifiedBy: personOf(m.lastModifiedBy),
  };
}

export function buildCitationMapsFromStreaming(
  rawCitations: StreamingCitationData[]
): CitationMaps {
  const citations: Record<string, CitationData> = {};
  const sources: Record<string, string> = {};
  const sourcesOrder: string[] = [];
  const citationsOrder: Record<number, string> = {};

  for (const raw of rawCitations) {
    const tempId = `streaming-${raw.chunkIndex}`;
    if (raw.unavailable || isChatCitation(raw.metadata)) {
      if (typeof raw.chunkIndex === 'number') {
        citations[tempId] = unavailableCitation(tempId, raw.chunkIndex);
        citationsOrder[raw.chunkIndex] = tempId;
      }
      continue;
    }
    const metadata = raw.metadata;
    if (!metadata) continue;

    const normalized: CitationData = {
      citationId: tempId,
      content: raw.content,
      blockType: metadata.blockType || undefined,
      chunkIndex: raw.chunkIndex,
      recordId: metadata.recordId,
      recordName: metadata.recordName || 'Untitled Document',
      connector: metadata.connector || '',
      connectorId: metadata.connectorId || undefined,
      connectorInstanceName: metadata.connectorInstanceName || undefined,
      recordType: metadata.recordType || '',
      webUrl: metadata.webUrl,
      mimeType: metadata.mimeType || '',
      extension: metadata.extension || '',
      pageNum: filterValidNumbers(metadata.pageNum),
      blockNum: filterValidNumbers(metadata.blockNum),
      previewRenderable: metadata.previewRenderable ?? false,
      hideWeburl: metadata.hideWeburl ?? false,
      citationType: raw.citationType || '',
      origin: metadata.origin,
      boundingBox: metadata.bounding_box,
      updatedAt: metadata.updatedAt || undefined,
      ...provenanceOf(metadata),
      ...positionOf(metadata),
    };

    citations[tempId] = normalized;
    citationsOrder[raw.chunkIndex] = tempId;

    if (!sources[metadata.recordId]) {
      sources[metadata.recordId] = tempId;
      sourcesOrder.push(metadata.recordId);
    }
  }

  return { citations, sources, sourcesOrder, citationsOrder };
}

// ---------------------------------------------------------------------------
// Empty / default maps
// ---------------------------------------------------------------------------

export function emptyCitationMaps(): CitationMaps {
  return {
    citations: {},
    sources: {},
    sourcesOrder: [],
    citationsOrder: {},
  };
}

/**
 * URL for a real `<a href>` so the browser context menu offers "Copy link" /
 * "Open in new tab" (modifier-click). Returns undefined when the backend hides
 * the URL, none is present, or it is not one `safeRecordUrl` allows (as for the other source links).
 */
export function getCitationCopyHref(citation: CitationData): string | undefined {
  if (citation.hideWeburl) return undefined;
  return safeRecordUrl(citation.webUrl);
}

// ---------------------------------------------------------------------------
// Derived helpers
// ---------------------------------------------------------------------------

/**
 * Count how many citations reference each source (recordId).
 * Returns a map of recordId → count.
 */
export function getCitationCountBySource(
  maps: CitationMaps
): Record<string, number> {
  const counts: Record<string, number> = {};
  for (const citation of Object.values(maps.citations)) {
    counts[citation.recordId] = (counts[citation.recordId] || 0) + 1;
  }
  return counts;
}
