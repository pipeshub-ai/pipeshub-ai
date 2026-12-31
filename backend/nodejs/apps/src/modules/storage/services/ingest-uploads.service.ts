/**
 * Signed uploads: where an upload's objects live, the link local storage signs, and the first-bytes check.
 *
 * A client writes only the temporary key. A finished upload is copied to a new key the client was never given, and
 * the copy is what is checked and kept. The paths are their own (`ingest/`): connector, record and upload clean-up
 * jobs do not look there, so whoever asked for an upload also deletes it.
 */
import { createHash, createHmac, timingSafeEqual } from 'crypto';
import type { UploadContent } from '../types/storage.service.types';
import { getFullDocumentPath } from '../utils/utils';

export const UPLOAD_LINK_TTL_SECONDS = 15 * 60;
/** A PDF header may follow up to 1 KB of other bytes. */
export const UPLOAD_HEAD_BYTES = 1024;
/** No dot, slash or percent sign: an id can never step out of its folder. */
export const UPLOAD_ID = /^[A-Za-z0-9_-]{1,64}$/;
const TEMPORARY_NAME = 'pending';

export const UPLOAD_TOKEN_HEADER = 'x-upload-token';
export const LOCAL_UPLOAD_PATH = '/api/v1/document/ingest-uploads/local';
/** Sends the local link takes at once, in one process. */
export const UPLOAD_SENDS_PER_PROCESS = 32;
export const UPLOAD_SENDS_PER_ORG = 8;
export const UPLOAD_RETRY_AFTER_SECONDS = 5;
/** Local disk is shared with the rest of the install, so an upload never takes the last of it. */
export const UPLOAD_MIN_FREE_BYTES = 1024 ** 3;

export interface UploadRef {
  orgId: string;
  connectorId: string;
  uploadId: string;
}

const uploadPath = ({ connectorId, uploadId }: UploadRef): string =>
  `ingest/${connectorId}/${uploadId}`;

export const temporaryKey = (ref: UploadRef): string =>
  `${getFullDocumentPath(ref.orgId, uploadPath(ref))}/${TEMPORARY_NAME}`;

export const copyFolder = (ref: UploadRef, copyId: string): string =>
  getFullDocumentPath(ref.orgId, `${uploadPath(ref)}/${copyId}`);

/** Where an attempt writes the copy. Its lease is in the name, so no attempt can touch the file of another. */
export const copyKey = (
  ref: UploadRef,
  copyId: string,
  lease: string,
): string => `${copyFolder(ref, copyId)}/content-${lease}`;

export const isCopyId = (copyId: string): boolean =>
  UPLOAD_ID.test(copyId) && copyId !== TEMPORARY_NAME;

export interface UploadLink extends UploadRef {
  size: number;
  sha256: string;
  /** Epoch seconds. */
  expires: number;
}

/** The key local upload links are signed with: its own, so no other token passes as one, nor one as another. */
export const uploadLinkKey = (scopedJwtSecret: string): Buffer =>
  createHmac('sha256', scopedJwtSecret)
    .update('pipeshub/storage/ingest-upload/v1')
    .digest();

const mac = (key: Buffer, body: string): Buffer =>
  createHmac('sha256', key).update(body).digest();

export function signUploadLink(key: Buffer, link: UploadLink): string {
  const body = Buffer.from(JSON.stringify(link)).toString('base64url');
  return `${body}.${mac(key, body).toString('base64url')}`;
}

/** The link a token names, or null when it was not signed here or its time has passed. */
export function readUploadLink(
  key: Buffer,
  token: string,
  nowMs: number = Date.now(),
): UploadLink | null {
  const [body, signature, extra] = token.split('.');
  if (!body || !signature || extra !== undefined) return null;
  const expected = mac(key, body);
  const given = Buffer.from(signature, 'base64url');
  if (given.length !== expected.length || !timingSafeEqual(given, expected)) {
    return null;
  }
  const link = JSON.parse(
    Buffer.from(body, 'base64url').toString(),
  ) as UploadLink;
  return nowMs < link.expires * 1000 ? link : null;
}

/** One send per temporary key, and only so many per org and process. */
export class UploadSends {
  private readonly open = new Map<string, { orgId: string; size: number }>();

  /** A release to call once the send is over, or null when it has to wait. */
  take(key: string, orgId: string, size: number): (() => void) | null {
    const ofOrg = [...this.open.values()].filter((s) => s.orgId === orgId);
    if (
      this.open.has(key) ||
      this.open.size >= UPLOAD_SENDS_PER_PROCESS ||
      ofOrg.length >= UPLOAD_SENDS_PER_ORG
    ) {
      return null;
    }
    this.open.set(key, { orgId, size });
    return () => void this.open.delete(key);
  }

  /** The bytes the open sends may still write. */
  openBytes(): number {
    return [...this.open.values()].reduce((sum, s) => sum + s.size, 0);
  }
}

/**
 * Reads an object through once: its size, its SHA-256 and its first bytes. It
 * stops past `maxBytes`, and the size it answers is then more than that.
 */
export async function readContent(
  source: AsyncIterable<unknown>,
  headBytes: number,
  maxBytes: number,
): Promise<UploadContent> {
  const hash = createHash('sha256');
  const first: Buffer[] = [];
  let size = 0;
  let held = 0;
  for await (const chunk of source) {
    const bytes = chunk as Buffer;
    hash.update(bytes);
    size += bytes.length;
    if (held < headBytes) {
      const part = bytes.subarray(0, headBytes - held);
      first.push(part);
      held += part.length;
    }
    if (size > maxBytes) break;
  }
  return { size, sha256: hash.digest('hex'), head: Buffer.concat(first) };
}

const startsWith =
  (...signatures: string[]) =>
  (head: Buffer): boolean =>
    signatures.some((hex) => {
      const magic = Buffer.from(hex, 'hex');
      return head.subarray(0, magic.length).equals(magic);
    });

const ZIP = ['504b0304', '504b0506'];
// Old Office files, and new ones saved with a password.
const OLE2 = 'd0cf11e0a1b11ae1';
const office = startsWith(...ZIP, OLE2);
const zipped = startsWith(...ZIP);

/** Types whose files always start the same way. A type that is not here is not checked. */
const SIGNATURES: Readonly<Record<string, (head: Buffer) => boolean>> = {
  pdf: (head) => head.includes('%PDF-'),
  png: startsWith('89504e470d0a1a0a'),
  jpg: startsWith('ffd8ff'),
  jpeg: startsWith('ffd8ff'),
  gif: startsWith('474946383761', '474946383961'),
  webp: (head) =>
    head.subarray(0, 4).toString('latin1') === 'RIFF' &&
    head.subarray(8, 12).toString('latin1') === 'WEBP',
  doc: office,
  docx: office,
  xls: office,
  xlsx: office,
  ppt: office,
  pptx: office,
  odt: zipped,
  ods: zipped,
  odp: zipped,
  zip: zipped,
  gz: startsWith('1f8b'),
  '7z': startsWith('377abcaf271c'),
};

const UNICODE_MARKS = startsWith('fffe', 'feff', '0000feff');

/** Whether a file's first bytes can be those of its type. An empty file fits every type. */
export function fitsType(
  extension: string,
  mimeType: string,
  head: Buffer,
): boolean {
  if (head.length === 0) return true;
  // Only the table's own names: the extension comes from a request.
  const signature = Object.hasOwn(SIGNATURES, extension)
    ? SIGNATURES[extension]
    : undefined;
  if (signature !== undefined) return signature(head);
  // Text holds no NUL byte, except as UTF-16 or UTF-32 with its mark.
  if (mimeType.startsWith('text/'))
    return !head.includes(0) || UNICODE_MARKS(head);
  return true;
}
