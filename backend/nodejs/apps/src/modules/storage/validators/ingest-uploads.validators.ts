import { z } from 'zod';
import { isCopyId, UPLOAD_ID } from '../services/ingest-uploads.service';

const id = z.string().regex(UPLOAD_ID, 'Not an upload id');
const copyId = z.string().refine(isCopyId, 'Not a copy id');
const extension = z
  .string()
  .regex(/^[a-z0-9]{1,16}$/, 'A lower-case file extension without the dot');
const size = z.number().int().min(0).max(Number.MAX_SAFE_INTEGER);
const sha256 = z
  .string()
  .regex(/^[0-9a-f]{64}$/, 'A SHA-256 in lower-case hex');

// Strict bodies: an org id in one is refused, not ignored.
export const SignUploadSchema = z.object({
  body: z.strictObject({
    connectorId: id,
    uploadId: id,
    extension,
    size,
    sha256,
    // The caller sends the file itself, so the link need not name the address clients use.
    forServer: z.boolean().optional(),
  }),
});

export const CompleteUploadSchema = z.object({
  body: z.strictObject({
    connectorId: id,
    uploadId: id,
    copyId,
    extension,
    size,
    sha256,
  }),
});

export const DeleteUploadSchema = z.object({
  body: z.strictObject({
    connectorId: id,
    uploadId: id,
    copyId: copyId.optional(),
  }),
});

export const LocalUploadSchema = z.object({
  query: z.strictObject({}),
});
