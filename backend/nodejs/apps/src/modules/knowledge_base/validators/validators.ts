import { z } from 'zod';
import { extensionToMimeType } from '../../storage/mimetypes/mimetypes';
import { FileRejectionReason } from '../../../libs/middlewares/file_processor/fp.constant';
import { guidCheck, integerCheck } from '../../../libs/utils/zod-formats';
import { containsFormatSpecifiers } from '../../../utils/xss-sanitization';

const rejectedFileSchema = z.object({
  originalname: z.string(),
  filePath: z.string(),
  size: z.number(),
  mimetype: z.string(),
  reason: z.enum(FileRejectionReason),
  error: z.string(),
});


/** Most author ids one Knowledge listing may filter by; the Python route refuses more too. */
export const MAX_KNOWLEDGE_HUB_AUTHOR_IDS = 20;
// A user or person node id as the graph stores write them.
const KNOWLEDGE_HUB_AUTHOR_ID = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$/;

const knowledgeHubPeopleIds = (name: string): z.ZodOptional<z.ZodString> =>
  z
    .string()
    .optional()
    .refine(
      (value) => {
        if (value === undefined) return true;
        const ids = value
          .split(',')
          .map((id) => id.trim())
          .filter((id) => id.length > 0);
        return (
          new Set(ids).size <= MAX_KNOWLEDGE_HUB_AUTHOR_IDS &&
          ids.every((id) => KNOWLEDGE_HUB_AUTHOR_ID.test(id))
        );
      },
      {
        message: `${name} takes at most ${MAX_KNOWLEDGE_HUB_AUTHOR_IDS} comma-separated user or person ids`,
      },
    );

/**
 * The Knowledge listing's query. Only `authorIds`, `modifierIds` and `kbIds` are checked here: the
 * other parameters pass through to the connectors service, which validates them.
 * The message never repeats the ids sent.
 */
export const knowledgeHubNodesSchema = z.object({
  query: z
    .object({
      authorIds: knowledgeHubPeopleIds('authorIds'),
      modifierIds: knowledgeHubPeopleIds('modifierIds'),
      // No listing ever filtered by it: ignored, it answered with everything the caller can see.
      kbIds: z
        .never({
          error:
            'kbIds is not a filter here. Send the collection ids in connectorIds.',
        })
        .optional(),
    })
    .loose(),
});

export const getRecordByIdSchema = z.object({
  params: z.object({ recordId: z.string().min(1) }),
  query: z.object({
    convertTo: z.string().optional(),
    // Registry version number for artifact records — resolved to a
    // storage-layer version index further downstream. Validated as a
    // plain non-negative integer string; never passed through unchecked.
    version: z.string().regex(/^\d+$/).optional(),
    // For viewing: a scanned PDF with its OCR text layer, when one is kept. Downloads leave it out.
    textLayer: z.enum(['true', 'false']).optional(),
  }),
});

export const downloadRecordWithTokenSchema = z.object({
  params: z.object({ recordId: z.string().min(1) }),
  query: z.object({ token: z.string().min(1).max(4096) }),
});

export const updateRecordSchema = z.object({
  body: z.object({
    fileBuffer: z.any().optional(),
    recordName: z.string().max(255).optional(),
  }),
  params: z.object({
    recordId: z.string(),
  }),
});

export const deleteRecordSchema = z.object({
  params: z.object({ recordId: z.string().min(1) }),
});

export const restoreRecordSchema = z.object({
  params: z.object({ recordId: z.string().min(1) }),
});

// Matches MAX_RESTORE_RECORD_IDS in the connector service.
export const MAX_RESTORE_RECORD_IDS = 100;

export const restoreRecordsSchema = z.object({
  body: z.object({
    recordIds: z
      .array(z.string().min(1))
      .min(1, 'Choose at least one item to restore.')
      .max(
        MAX_RESTORE_RECORD_IDS,
        `Restore at most ${MAX_RESTORE_RECORD_IDS} items at a time.`,
      ),
  }),
});

// The largest trash page a request may ask for.
export const MAX_TRASH_PAGE_SIZE = 100;
// Matches MAX_TRASH_CURSOR_LENGTH in the connector service.
export const MAX_TRASH_CURSOR_LENGTH = 1024;

const positiveIntString = (label: string, max?: number) =>
  z
    .string()
    .regex(/^\d{1,9}$/, `${label} must be a whole number.`)
    .refine((val) => {
      const n = Number(val);
      return n >= 1 && (max === undefined || n <= max);
    }, max === undefined ? `${label} must be 1 or more.` : `${label} must be between 1 and ${max}.`);

export const listTrashSchema = z.object({
  params: z.object({ kbId: z.string().min(1) }),
  query: z.object({
    page: positiveIntString('Page').optional(),
    limit: positiveIntString('Limit', MAX_TRASH_PAGE_SIZE).optional(),
    cursor: z
      .string()
      .min(1, 'Cursor must not be empty.')
      .max(MAX_TRASH_CURSOR_LENGTH, `Cursor must be at most ${MAX_TRASH_CURSOR_LENGTH} characters.`)
      .optional(),
  }),
});

export const reindexRecordSchema = z.object({
  params: z.object({ recordId: z.string().min(1) }),
  body: z
    .object({
      depth: z.number().check(integerCheck()).min(-1).max(100).optional(),
      statusFilters: z.array(z.string()).optional(),
      // A user's Force reindex: every stored result is bypassed and paid for again.
      force: z.boolean().optional(),
    })
    .optional(),
});

export const reindexRecordGroupSchema = z.object({
  params: z.object({ recordGroupId: z.string().min(1) }),
  body: z
    .object({
      depth: z.number().check(integerCheck()).min(-1).max(100).optional(),
      statusFilters: z.array(z.string()).optional(),
    })
    .optional(),
});

/**
 * Schema for the processed file buffer with metadata attached.
 * This is set by the file processor middleware after parsing files_metadata.
 */
const fileBufferSchema = z.object({
  buffer: z.any().optional(),
  mimetype: z.string().refine(
    (value) => Object.values(extensionToMimeType).includes(value),
    { message: 'Invalid MIME type' },
  ),
  originalname: z.string(),
  size: z.number(),
  lastModified: z.number(),
  filePath: z.string(),
});

const uploadRecordsBodySchema = z.object({
  recordName: z.string().min(1).optional(),
  recordType: z.string().min(1).optional(),
  origin: z.string().min(1).optional(),
  isVersioned: z
    .union([
      z.boolean(),
      z.string().transform((val, ctx) => {
        if (val === '' || val === 'false' || val === '0') return false;
        if (val === 'true' || val === '1') return true;
        // Non-fatal, so the union reports this text rather than "isn't valid".
        ctx.addIssue({
          code: 'custom',
          continue: true,
          message: 'isVersioned must be true, false, 1 or 0',
        });
        return z.NEVER;
      }),
    ])
    .optional()
    .default(true),

  // Processed file buffers (set by file processor middleware)
  fileBuffers: z.array(fileBufferSchema).optional(),
  fileBuffer: fileBufferSchema.optional(),
  // Set by the file processor for files it rejected (oversize / unsupported).
  // Declared so validation doesn't strip it before the handler reads it.
  rejectedFiles: z.array(rejectedFileSchema).optional(),

  // Files metadata JSON string - parsed by file processor
  // Format: [{ file_path: string, last_modified: number }, ...]
  files_metadata: z
    .string()
    .optional()
    .refine(
      (val) => {
        if (!val) return true;
        try {
          const parsed = JSON.parse(val);
          if (!Array.isArray(parsed)) return false;
          // Validate each entry has required fields
          return parsed.every(
            (entry: any) =>
              typeof entry.file_path === 'string' &&
              typeof entry.last_modified === 'number',
          );
        } catch {
          return false;
        }
      },
      {
        message:
          'files_metadata must be a valid JSON array with { file_path, last_modified } objects',
      },
    ),
});

export const uploadRecordsSchema = z.object({
  body: uploadRecordsBodySchema,
  params: z.object({
    kbId: z.string().check(guidCheck()),
  }),
  query: z
    .object({
      folderId: z.string().min(1).optional(),
    })
    .default({}),
});

export const createKBSchema = z.object({
  body: z.object({
    kbName: z.string().min(1).max(255),
  }),
});

export const getKBSchema = z.object({
  params: z.object({ kbId: z.string().min(1) }),
});

export const listKnowledgeBasesSchema = z.object({
  query: z
    .object({
    page: z
      .string()
      .optional()
      .refine(
        (val) => {
          const parsed = parseInt(val || '1', 10);
          return !isNaN(parsed) && parsed > 0;
        },
        { message: 'Page must be a positive number' },
      ),

    limit: z
      .string()
      .optional()
      .refine(
        (val) => {
          const parsed = parseInt(val || '20', 10);
          return !isNaN(parsed) && parsed > 0 && parsed <= 100;
        },
        { message: 'Limit must be a number between 1 and 100' },
      ),

    search: z
      .string()
      .optional()
      .refine(
        (val) => {
          if (!val) return true;
          const trimmed = val.trim();
          
          // Check for HTML tags and XSS patterns
          // Optimized to prevent ReDoS: limit quantifiers
          const htmlTagPattern = /<[^>]{0,10000}>/i;
          // Pattern matches: <script...>...</script> including </script > with spaces
          // Updated to match any characters (except >) between script and > in closing tag
          const scriptTagPattern = /<[\s]*script[\s\S]{0,10000}?>[\s\S]{0,10000}?<\/[\s]*script[^>]{0,10000}>/gi;
          // Explicit pattern for closing script tags - matches any characters (except >) between script and >
          // This catches </script >, </script\t\n bar>, </script xyz>, etc.
          // Limited to 10000 chars to prevent ReDoS
          const scriptClosingTagPattern = /<\/[\s]*script[^>]{0,10000}>/gi;
          // Optimized to prevent ReDoS: limit attribute value length
          const eventHandlerPattern = /\b(on\w+\s*=\s*["']?[^"'>]{0,1000}["']?)/i;
          const javascriptProtocolPattern = /javascript:/i;
          
          if (
            htmlTagPattern.test(trimmed) ||
            scriptTagPattern.test(trimmed) ||
            scriptClosingTagPattern.test(trimmed) ||
            eventHandlerPattern.test(trimmed) ||
            javascriptProtocolPattern.test(trimmed)
          ) {
            return false;
          }
          
          return !containsFormatSpecifiers(trimmed);
        },
        { message: 'Search parameter contains potentially dangerous content (HTML tags, scripts, or format specifiers are not allowed)' },
      )
        .transform((val, ctx) => {
          if (!val) return undefined;
          const trimmed = val.trim();
          if (trimmed.length > 1000) {
            ctx.addIssue({
              code: 'too_big',
              origin: 'string',
              maximum: 1000,
              inclusive: true,
              message: 'Search term too long (max 1000 characters)',
            });
            return z.NEVER;
          }
          return trimmed || undefined;
        }),

    permissions: z
      .string()
      .optional()
      .transform((val) =>
        val
          ? val.split(',').filter((permission) => permission.trim() !== '')
          : undefined,
      ),

    sortBy: z
      .string()
      .optional()
      .refine(
        (val) => {
          const allowedSortFields = [
            'createdAtTimestamp',
            'updatedAtTimestamp',
            'name',
            'userRole',
          ];
          return !val || allowedSortFields.includes(val);
        },
        { message: 'Invalid sort field' },
      ),

    sortOrder: z.enum(['asc', 'desc']).optional(),
  })
    .strict(), // Reject unknown query parameters
});

export const updateKBSchema = z.object({
  body: z.object({
    kbName: z.string().min(1).max(255).optional(),
  }),
  params: z.object({
    kbId: z.string().check(guidCheck()),
  }),
});

export const deleteKBSchema = z.object({
  params: z.object({ kbId: z.string().min(1) }),
});

export const FOLDER_NAME_SEPARATOR_MESSAGE =
  'Folder names cannot contain "/" or "\\".';

export const FOLDER_NAME_DOT_MESSAGE =
  'Folder names cannot be ".", ".." or only whitespace.';

// "." and ".." are path components, not names: a folder literally named "." or
// ".." pollutes the tree (breadcrumbs read "..") and misleads export/sync tools.
// The connector stores the trimmed name, so " .. " is the same case, and a name
// that trims to nothing is not a name. Any other name with dots (".env",
// "..keep", "...", "a.b") is a real name and is left alone. An empty string is
// left to `.min(1)` so it gets one message, not two.
const isDotOrBlankFolderName = (name: string): boolean => {
  const trimmed = name.trim();
  return (
    name.length > 0 && (trimmed === '' || trimmed === '.' || trimmed === '..')
  );
};

// Folder uploads read a file's path as folder names joined by "/" (Windows
// clients send "\\"), so a name holding a separator reads as two folders.
const folderNameSchema = z
  .string()
  .min(1)
  .max(255)
  .refine((name) => !/[\\/]/.test(name), {
    message: FOLDER_NAME_SEPARATOR_MESSAGE,
  })
  .refine((name) => !isDotOrBlankFolderName(name), {
    message: FOLDER_NAME_DOT_MESSAGE,
  });

export const createFolderSchema = z.object({
  body: z
    .object({
      folderName: folderNameSchema,
      folderId: z.unknown().optional(),
      parentId: z.unknown().optional(),
      parent_id: z.unknown().optional(),
    })
    .refine(
      (data) =>
        data.folderId === undefined &&
        data.parentId === undefined &&
        data.parent_id === undefined,
      {
        message: 'To create a subfolder, use the subfolder route.',
      },
    ),
  params: z.object({
    kbId: z.string().check(guidCheck()),
    folderId: z.string().check(guidCheck()).optional(),
  }),
  query: z
    .object({
      folderId: z.string().min(1).optional(),
      parentId: z.unknown().optional(),
      parent_id: z.unknown().optional(),
    })
    .refine(
      (data) => data.parentId === undefined && data.parent_id === undefined,
      {
        message: 'To create a subfolder, use the subfolder route.',
      },
    ),
});

export const kbPermissionSchema = z.object({
  body: z.object({
    userIds: z.array(z.string()).optional(),
    teamIds: z.array(z.string()).optional(),
    role: z.enum(['OWNER', 'WRITER', 'READER']).optional(), // Optional for teams
  }).refine((data) => (data.userIds && data.userIds.length > 0) || (data.teamIds && data.teamIds.length > 0),
    {
      message: 'At least one user or team ID is required',
      path: ['userIds'],
    },
  ).refine((data) => {
    // Role is required if users are provided
    if (data.userIds && data.userIds.length > 0) {
      return data.role !== undefined && data.role !== null;
    }
    return true;
  }, {
    message: 'Role is required when adding users',
    path: ['role'],
  }),
  params: z.object({
    kbId: z.string().check(guidCheck()),
  }),
});

export const updateFolderSchema = z.object({
  body: z.object({
    folderName: folderNameSchema,
  }),
  params: z.object({ kbId: z.string().min(1), folderId: z.string().min(1) }),
});

export const deleteFolderSchema = z.object({
  params: z.object({ kbId: z.string().min(1), folderId: z.string().min(1) }),
});

export const getPermissionsSchema = z.object({
  params: z.object({ kbId: z.string().min(1) }),
});

export const updatePermissionsSchema = z.object({
  body: z.object({
    role: z.enum(['OWNER', 'WRITER', 'READER']),
    userIds: z.array(z.string()).optional(),
    teamIds: z.array(z.string()).optional(), // Teams don't have roles, so this will be ignored
  }).refine((data) => {
    // Only users can be updated (teams don't have roles)
    if (data.teamIds && data.teamIds.length > 0) {
      return false;
    }
    return true;
  }, {
    message: 'Teams do not have roles. Only user permissions can be updated.',
    path: ['teamIds'],
  }),
  params: z.object({
    kbId: z.string().check(guidCheck()),
  }),
});

export const deletePermissionsSchema = z.object({
  body: z.object({
    userIds: z.array(z.string()).optional(),
    teamIds: z.array(z.string()).optional(),
  }),
  params: z.object({
    kbId: z.string().check(guidCheck()),
  }),
});

export const moveRecordSchema = z.object({
  body: z.object({
    newParentId: z.string().nullable(),
  }),
  params: z.object({
    kbId: z.string().check(guidCheck()),
    recordId: z.string().min(1),
  }),
});

// Each person's switch for the bundled Acme Corp demo data; null goes back to the default.
export const demoDataPreferenceSchema = z.object({
  body: z.object({ include: z.boolean().nullable() }).strict(),
});

// Admins only: turn the demo off, or back on, for the whole organization.
export const demoDataWorkspaceSchema = z.object({
  body: z.object({ enabled: z.boolean() }).strict(),
});
