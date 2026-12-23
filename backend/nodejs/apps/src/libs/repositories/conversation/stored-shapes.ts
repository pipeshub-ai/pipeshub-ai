/**
 * Store-neutral shaping of what the document schemas kept of a value, shared by both stores and by the turn code that
 * builds a stored answer (pg-schema.ts holds the rest of the conversation shapes).
 */
import { newObjectId } from '../ids';
import { CITATION_VERIFICATION_FIELDS, cleanCitation } from './citation-fields';
import type { NewCitation } from './types';

export type Obj = Record<string, unknown>;

export const isObj = (v: unknown): v is Obj =>
  v !== null && typeof v === 'object' && !Array.isArray(v);

/** The named fields of `v` that are set; undefined is "not set" (JSON drops it too). */
export function pick(v: unknown, keys: readonly string[]): Obj {
  const out: Obj = {};
  if (!isObj(v)) return out;
  for (const k of keys) if (v[k] !== undefined) out[k] = v[k];
  return out;
}

export const list = (v: unknown): unknown[] => (Array.isArray(v) ? v : []);

/** The value as JSON would carry it: undefined fields dropped, dates as strings. */
export const clean = <T>(v: T): T => JSON.parse(JSON.stringify(v ?? null)) as T;

const CITATION_METADATA = [
  'blockNum',
  'pageNum',
  'sheetNum',
  'slideNumber',
  'sheetName',
  'subcategoryLevel1',
  'subcategoryLevel2',
  'subcategoryLevel3',
  'categories',
  'departments',
  'connector',
  'connectorId',
  // A live source's kind and its id there, as the document schema keeps them.
  'sourceKind',
  'externalRecordId',
  'connectorInstanceName',
  'recordType',
  'orgId',
  'blockType',
  'blockText',
  'mimeType',
  'recordId',
  'recordVersion',
  'topics',
  'languages',
  'recordName',
  'origin',
  'extension',
  '_id',
  'score',
  '_collection_name',
  'webUrl',
  'previewRenderable',
  'hideWeburl',
  'updatedAt',
  // A citation of a deleted record (`record-redaction.ts`): a fork's copy stays redacted.
  'recordDeleted',
  // The verification fields (CIT-1a: kept, not yet written), cleaned by `cleanCitation`.
  ...CITATION_VERIFICATION_FIELDS,
] as const;

export function shapeCitationMetadata(v: unknown): Obj {
  const m = cleanCitation(undefined, pick(v, CITATION_METADATA)).metadata;
  m.recordVersion ??= 0;
  m.previewRenderable ??= true;
  for (const k of ['blockNum', 'pageNum', 'departments', 'topics', 'languages'])
    m[k] ??= [];
  // An explicit null is kept, as the document schema keeps it; an absent list is empty.
  m.bounding_box =
    isObj(v) && v.bounding_box === null
      ? null
      : list(isObj(v) ? v.bounding_box : undefined).map((b) => ({
          ...pick(b, ['x', 'y']),
          _id: newObjectId(),
        }));
  return m;
}

/** Citation metadata as the document schema stored it: its fields only, defaults filled, an id on each bounding box. */
export const storedCitationMetadata = (
  c: NewCitation,
): Record<string, unknown> => clean(shapeCitationMetadata(c.metadata));

/** A citation's text as the stores keep it: none for a chat citation (R4-1). */
export const storedCitationContent = (c: NewCitation): string =>
  cleanCitation(c.content, c.metadata).content as string;
