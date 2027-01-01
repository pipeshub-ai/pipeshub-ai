import { z } from 'zod';
import {
  CONNECTOR_DOCUMENT_PAGE_MAX,
  CONNECTOR_VRID_PAGE_MAX,
  MAX_REQUESTED_SIGNED_URL_TTL_SECONDS,
  RELOCATE_MAX_MOVES,
  MAX_MISSING_DOCUMENT_IDS,
  ARTIFACT_MAX_FILES_PER_CALL,
  PAID_RESULT_LIST_PAGE,
  PAID_RESULT_MAX_FILES_PER_CALL,
  PAID_RESULT_PURGE_BATCH_MAX,
} from '../constants/constants';
import {
  isPaidResultListPrefix,
  isPaidResultPath,
  isPaidResultManifestPath,
  isPaidResultObjectPath,
  isPaidResultMarkerPath,
  ETAG_VALUE,
  RECORD_ID,
} from '../utils/paid-results';
import { messageWhenPresent } from '../../../libs/utils/validation.utils';
import { integerCheck } from '../../../libs/utils/zod-formats';

const OBJECT_ID_REGEX = /^[0-9a-fA-F]{24}$/;

// Mongoose casts a malformed id deep inside the query and answers 500, so it is
// refused here, before any handler runs.
const documentIdSchema = z.string().regex(OBJECT_ID_REGEX, {
  message:
    "The document id in the address isn't valid. Use the 24-character id PipesHub returned when the document was uploaded or created, then try again.",
});

// Common Schema Components
export const Headers = z.object({
  authorization: z.string(),
});

export const DocumentIdParams = z.object({
  params: z.object({
    documentId: documentIdSchema,
  }),
  headers: Headers,
  body: z.object({
    fileBuffer: z.any().optional(),
  }),
});

/**
 * `GET /internal/:documentId`: `verify=1` (or `true`) asks for the stored object's real size and ETag and a trusted fingerprint.
 * Any other value is refused, so a typo is not read as "unverified".
 */
export const DocumentInfoParams = z.object({
  params: z.object({
    documentId: documentIdSchema,
  }),
  headers: Headers,
  query: z.object({
    verify: z.enum(['1', 'true']).optional(),
  }),
  body: z.object({
    fileBuffer: z.any().optional(),
  }),
});

// Purges delete for good, so only a well-formed id may reach the query.
export const PurgeDocumentParams = z.object({
  params: z.object({
    documentId: z.string().regex(/^[0-9a-f]{24}$/i, 'Not a document id'),
  }),
});

export const PurgeConversationParams = z.object({
  params: z.object({
    conversationId: z
      .string()
      .regex(/^[0-9a-f]{24}$/i, 'Not a conversation id'),
  }),
});

const virtualRecordIdSchema = z
  .string()
  .regex(/^[A-Za-z0-9_-]{1,128}$/, 'Not a virtual record id');

// Same rule as the connector routes: the id becomes a storage prefix, and a
// decoded "%2F" would otherwise name another connector's folder.
const connectorIdSchema = z
  .string()
  .regex(
    /^[A-Za-z0-9_-]{1,64}$/,
    'Connector ID must be 1-64 chars of letters, digits, underscore, or hyphen',
  );

// The only files a revision holds. Anything else, including any `..`, a leading
// `/` or a backslash, never reaches a storage key.
const ARTIFACT_FILE_PATH =
  /^(?:manifest\.json|metadata\.json|groups\.json|reconciliation\.json|record\.json|properties\.json|(?:blocks|text)\/part-\d{4}\.jsonl|images\/[0-9a-f]{64}\.(?:png|jpg|webp)|enrich\/[a-z0-9_.-]+@\d+\.json)$/;

export const artifactPathSchema = z
  .string()
  .refine(
    (p) => ARTIFACT_FILE_PATH.test(p) && !p.includes('..'),
    'Not a file an artifact set can hold',
  );

const artifactRevSchema = z
  .string()
  .regex(/^[0-9a-f]{8,64}$/, 'rev must be 8 to 64 lowercase hex characters');

const uniquePaths = (paths: string[]): boolean =>
  new Set(paths).size === paths.length;

export const PresignArtifactsSchema = z.object({
  headers: Headers,
  body: z.object({
    // Accepted only to be compared with the token's org; see the controller.
    orgId: z.string().optional(),
    virtualRecordId: virtualRecordIdSchema,
    rev: artifactRevSchema,
    // The stored write the set is of; without it, the revision's one shared set.
    writeId: z
      .string()
      .regex(/^[0-9a-f]{32}$/, 'writeId must be 32 lowercase hex characters')
      .optional(),
    files: z
      .array(
        z.object({
          path: artifactPathSchema,
          contentType: z
            .string()
            .max(127)
            .regex(/^[\w.+-]+\/[\w.+-]+$/, 'Not a media type'),
        }),
      )
      .min(1)
      .max(ARTIFACT_MAX_FILES_PER_CALL)
      .refine((files) => uniquePaths(files.map((f) => f.path)), {
        message: 'Each path may appear only once',
      }),
  }),
});

export const ArtifactReadUrlsSchema = z.object({
  headers: Headers,
  params: z.object({
    documentId: documentIdSchema,
  }),
  body: z.object({
    orgId: z.string().optional(),
    paths: z
      .array(artifactPathSchema)
      .min(1)
      .max(ARTIFACT_MAX_FILES_PER_CALL)
      .refine(uniquePaths, { message: 'Each path may appear only once' }),
  }),
});

// Express puts the `*` of `/files/*` at params[0].
export const ArtifactFileParams = z.object({
  headers: Headers,
  params: z.object({
    documentId: documentIdSchema,
    0: artifactPathSchema,
  }),
});

export const PurgeArtifactSetSchema = z.object({
  headers: Headers,
  params: z.object({
    documentId: documentIdSchema,
  }),
  // Strict: a misspelt `ifunchangedsince` must be refused, not read as no
  // stamp (an unfenced delete).
  query: z
    .object({
      // Epoch ms: the write stamp the caller listed the revision with.
      // A string of digits only: coercion would read '' as 0 and ['1'] as 1.
      ifUnchangedSince: z
        .string()
        .regex(/^\d+$/)
        .transform(Number)
        .refine(Number.isSafeInteger)
        .optional(),
    })
    .strict(),
});

export const ListArtifactSetsSchema = z.object({
  headers: Headers,
  query: z.object({
    virtualRecordId: virtualRecordIdSchema,
  }),
});

export const PurgeVirtualRecordParams = z.object({
  params: z.object({
    virtualRecordId: virtualRecordIdSchema,
  }),
});

const treePath = z
  .string()
  .min(1)
  .refine(
    (p) => !p.split('/').includes('..') && !p.startsWith('/'),
    'path must be relative and must not contain ".." segments',
  );

export const MoveTreeSchema = z.object({
  headers: Headers,
  body: z
    .object({
      oldPath: treePath,
      newPath: treePath,
      virtualRecordId: z.string().min(1).optional(),
      virtualRecordIds: z.array(z.string().min(1)).optional(),
    })
    .refine(({ oldPath, newPath }) => !newPath.startsWith(`${oldPath}/`), {
      message: 'newPath must not be a descendant of oldPath',
    }),
});

export const RelocateVirtualRecordsSchema = z.object({
  headers: Headers,
  body: z.object({
    fromConnectorId: connectorIdSchema,
    moves: z
      .array(
        z.object({
          virtualRecordId: virtualRecordIdSchema,
          // Content envelopes only ever live under records/.
          newPath: treePath.refine(
            (p) => p.startsWith('records/'),
            'newPath must be under records/',
          ),
          connectorId: connectorIdSchema,
          recordGroupId: z.string().min(1).optional(),
        }),
      )
      .min(1)
      .max(RELOCATE_MAX_MOVES),
  }),
});

// The `next` of the previous page, sent back as it came: what it says is the document store's own.
const connectorCursor = z
  .string()
  .max(8192)
  .regex(/^[A-Za-z0-9_-]+$/, 'Not a listing cursor');

export const ConnectorVirtualRecordsSchema = z.object({
  params: z.object({
    connectorId: connectorIdSchema,
  }),
  query: z.object({
    after: connectorCursor.optional(),
    limit: z.coerce
      .number()
      .check(integerCheck())
      .min(1)
      .max(CONNECTOR_VRID_PAGE_MAX)
      .optional(),
  }),
  headers: Headers,
});

export const ConnectorDocumentsSchema = z.object({
  params: z.object({
    connectorId: connectorIdSchema,
  }),
  query: z.object({
    after: connectorCursor.optional(),
    limit: z.coerce
      .number()
      .check(integerCheck())
      .min(1)
      .max(CONNECTOR_DOCUMENT_PAGE_MAX)
      .optional(),
    // The folder the documents were uploaded to, as the uploader named it (below the org's root).
    path: treePath.optional(),
  }),
  headers: Headers,
});

// Ids are not checked for shape: one that is not an ObjectId cannot exist, and is answered missing.
export const MissingDocumentsSchema = z.object({
  headers: Headers,
  body: z.object({
    documentIds: z
      .array(z.string().min(1).max(64))
      .min(1)
      .max(MAX_MISSING_DOCUMENT_IDS),
  }),
});

export const UPLOADS_PAGE_SCAN_MAX = 2000;
const epochMs = z.coerce.number().check(integerCheck()).min(0);

// Only knowledge-base areas and the folder of dashboards' reports can be listed: the route answers with ids of rows the
// caller did not name.
export const UploadsPageSchema = z.object({
  query: z
    .object({
      prefix: z
        .string()
        .max(512)
        .regex(
          /^(PipesHub\/KnowledgeBase\/([^/]+\/)*|artifacts\/dashboards\/reports\/)$/,
          'Not a folder that can be listed',
        )
        .refine(
          (p) => !p.split('/').includes('..'),
          'Not a knowledge base folder',
        ),
      createdAfter: epochMs,
      createdBefore: epochMs,
      afterPath: z.string().max(2048).optional(),
      afterId: z
        .string()
        .regex(OBJECT_ID_REGEX, 'Not a document id')
        .optional(),
      scan: z.coerce
        .number()
        .check(integerCheck())
        .min(1)
        .max(UPLOADS_PAGE_SCAN_MAX)
        .optional(),
    })
    .refine((q) => (q.afterPath === undefined) === (q.afterId === undefined), {
      message: 'afterPath and afterId go together',
    }),
  headers: Headers,
});

export const DocumentIdParamsWithVersion = z.object({
  params: z.object({
    documentId: documentIdSchema,
  }),
  headers: Headers,
  query: z.object({
    version: z
      .string()
      .optional()
      .transform((val) => (val ? Number(val) : undefined))
      .refine((num) => num === undefined || num >= 0, {
        message: 'version must be greater than or equal to zero',
      }),
    expirationTimeInSeconds: z
      .string()
      .optional()
      .transform((val) => (val ? Number(val) : undefined))
      .refine(
        (num) =>
          num === undefined ||
          (num > 0 && num <= MAX_REQUESTED_SIGNED_URL_TTL_SECONDS),
        {
          message: `expirationTimeInSeconds must be between 1 and ${MAX_REQUESTED_SIGNED_URL_TTL_SECONDS} (7 days)`,
        },
      ),
    // Local storage only: the file identity (ETag) the caller verified; a download of any other file identity answers 412.
    ifMatch: z.string().min(1).max(200).optional(),
    // A link for a browser: the name the file is saved under (always an attachment), and S3/Azure check the object first.
    // Storage cuts it to DOWNLOAD_NAME_MAX_LENGTH and falls back to the document's name when nothing usable is left,
    // so this only bounds the input.
    fileName: z.string().max(1024).optional(),
  }),
});

export const DirectUploadSchema = z.object({
  query: z.object({}),
  params: z.object({
    documentId: documentIdSchema,
  }),
  headers: Headers,
});

export const UploadNewSchema = z.object({
  body: z
    .object({
      documentName: z.string(),
      documentPath: z.string().optional(),
      alternateDocumentName: z.string().optional(),
      permissions: z.string().optional(),
      customMetadata: z.any().optional(),
      isVersionedFile: z.string(),
      fileBuffer: z.any().optional(),
      fileBuffers: z.array(z.any()).optional(),
    })
    .refine(
      (data) => {
        return Boolean(data.fileBuffer) || Boolean(data.fileBuffers);
      },
      {
        message: 'fileBuffer or fileBuffers must be present',
      },
    ),
  query: z.object({}),
  params: z.object({}),
  headers: Headers,
});

export const UploadNextVersionSchema = z.object({
  params: z.object({
    documentId: documentIdSchema,
  }),
  body: z.object({
    currentVersionNote: z.string().optional(),
    nextVersionNote: z.string().optional(),
    fileBuffer: z.any().optional(),
  }),
});

// Document Operation Schemas
export const GetBufferSchema = z.object({
  body: z.object({}),
  query: z.object({
    version: z
      .string()
      .optional()
      .transform((val) => (val ? Number(val) : undefined))
      .pipe(z.number().min(0).optional()),
  }),
  params: z.object({
    documentId: documentIdSchema,
  }),
  headers: Headers,
});

export const RollBackToPreviousVersionSchema = GetBufferSchema.extend({
  body: z.object({
    note: z.string(),
    version: z
      .number(messageWhenPresent('version must be an integer'))
      .check(integerCheck('version must be an integer'))
      .min(0, { message: 'version must be >= 0' })
      .optional(),
  }),
});

export const ConnectorIdParams = z.object({
  params: z.object({
    connectorId: connectorIdSchema,
  }),
  headers: Headers,
});

export const CreateDocumentSchema = z.object({
  body: z.object({
    documentName: z.string(),
    alternateDocumentName: z.string().optional(),
    documentPath: z.string(),
    permissions: z.string().optional(),
    metaData: z.any().optional(),
    customMetadata: z
      .array(z.object({ key: z.string(), value: z.any().optional() }))
      .optional(),
    isVersionedFile: z.boolean().optional(),
    extension: z.string(),
  }),
  query: z.object({}),
  params: z.object({}),
  headers: Headers,
});
export const FlatRecordDocumentsQuery = z.object({
  query: z.object({
    after: documentIdSchema.optional(),
    limit: z.coerce.number().check(integerCheck()).min(1).max(1000).optional(),
  }),
});

// Paid-result cache. The org is never a parameter: it comes from the storage
// token, and a body or query that names another one is refused by the controller.
const paidResultRecordIdSchema = z
  .string()
  .regex(RECORD_ID, 'Not a record id')
  // "org" is the route that deletes the whole org's cache.
  .refine((id) => id !== 'org', 'Not a record id');

const paidResultPathSchema = z
  .string()
  .refine(isPaidResultPath, 'Not a file the paid-result cache can hold');

// Readable like a result; the signed-URL modes that write refuse it (see the mode check below).
const paidResultReadablePathSchema = z
  .string()
  .refine(
    (p) => isPaidResultPath(p) || isPaidResultMarkerPath(p),
    'Not a file the paid-result cache can hold',
  );

const etagSchema = z.string().regex(ETAG_VALUE, 'Not an ETag');

const uniqueItems = (items: string[]): boolean =>
  new Set(items).size === items.length;

export const PresignPaidResultsSchema = z.object({
  headers: Headers,
  body: z.object({
    orgId: z.string().optional(),
    recordId: paidResultRecordIdSchema,
    files: z
      .array(
        z
          .object({
            path: paidResultReadablePathSchema,
            // `replace` is for a writer's own manifest, which it rewrites as it goes; `refresh` overwrites one
            // result object (a refresh run's, or one found unreadable); `bump` replaces one result object only
            // while its ETag is `etag` (a reuse refreshing the version). `put` never overwrites.
            mode: z.enum(['put', 'get', 'replace', 'refresh', 'bump']),
            etag: etagSchema.optional(),
          })
          .refine(
            (f) =>
              f.mode === 'replace'
                ? isPaidResultManifestPath(f.path) && f.etag === undefined
                : f.mode === 'refresh'
                  ? isPaidResultObjectPath(f.path) && f.etag === undefined
                  : f.mode === 'bump'
                    ? isPaidResultObjectPath(f.path) && f.etag !== undefined
                    : f.mode === 'get'
                      ? f.etag === undefined
                      : isPaidResultPath(f.path) && f.etag === undefined,
            { message: 'This mode does not apply to this path' },
          ),
      )
      .min(1)
      .max(PAID_RESULT_MAX_FILES_PER_CALL)
      .refine((files) => uniqueItems(files.map((f) => `${f.mode}:${f.path}`)), {
        message: 'Each path may appear only once per mode',
      }),
  }),
});

// Express puts the `*` of `/files/*` at params[0].
export const PaidResultFileParams = z.object({
  headers: Headers,
  params: z.object({
    recordId: paidResultRecordIdSchema,
    0: paidResultReadablePathSchema,
  }),
});

export const ListPaidResultsSchema = z.object({
  headers: Headers,
  params: z.object({ recordId: paidResultRecordIdSchema }),
  query: z
    .object({
      orgId: z.string().optional(),
      prefix: z
        .string()
        .refine(isPaidResultListPrefix, 'Not a listable prefix')
        .optional(),
      after: z.string().min(1).max(2048).optional(),
    })
    .strict(),
});

export const DeletePaidResultsSchema = z.object({
  headers: Headers,
  params: z.object({ recordId: paidResultRecordIdSchema }),
  body: z.object({
    orgId: z.string().optional(),
    paths: z
      .array(paidResultPathSchema)
      .min(1)
      .max(PAID_RESULT_LIST_PAGE)
      .refine(uniqueItems, { message: 'Each path may appear only once' }),
  }),
});

// A delete by version has a route of its own: a storage replica that does not know it answers 404, where one that
// merely ignored an `etags` field of the plain route would delete without the guard.
export const DeleteIfMatchPaidResultsSchema = z.object({
  headers: Headers,
  params: z.object({ recordId: paidResultRecordIdSchema }),
  body: z.object({
    orgId: z.string().optional(),
    items: z
      .array(z.object({ path: paidResultPathSchema, etag: etagSchema }))
      .min(1)
      .max(PAID_RESULT_LIST_PAGE)
      .refine((items) => uniqueItems(items.map((i) => i.path)), {
        message: 'Each path may appear only once',
      }),
  }),
});

export const PurgeCutoffPaidResultsSchema = z.object({
  headers: Headers,
  params: z.object({ recordId: paidResultRecordIdSchema }),
});

// The org is the token's: a body that names one (or any other field) is refused, not ignored.
export const PurgeBatchPaidResultsSchema = z.object({
  headers: Headers,
  body: z
    .object({
      recordIds: z
        .array(paidResultRecordIdSchema)
        .min(1)
        .max(PAID_RESULT_PURGE_BATCH_MAX)
        .refine(uniqueItems, {
          message: 'Each record id may appear only once',
        }),
    })
    .strict(),
});

export const PurgePaidResultsSchema = z.object({
  headers: Headers,
  params: z.object({ recordId: paidResultRecordIdSchema }),
  query: z
    .object({
      // Only objects last written before this instant (the store's clock, as `purge-cutoff` returned it) are removed.
      before: z.coerce.number().int().positive().optional(),
    })
    .strict(),
});

export const PurgeOrgPaidResultsSchema = z.object({
  headers: Headers,
});
