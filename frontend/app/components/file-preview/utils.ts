'use client';

import type { FileType, FilePreviewSource, FilePreviewTab, TabConfig, PaginationVisibility } from './types';
import { getMimeTypeExtension } from '@/lib/utils/file-icon-utils';
import type { RecordDetailsResponse } from '@/app/(main)/knowledge-base/types';
import type { ProcessedError } from '@/lib/api/api-error';
import { appLocale } from '@/lib/utils/app-locale';

/**
 * Resolve the authoritative file extension to feed the preview header icon.
 *
 * The record's display name is NOT a reliable type source — an uploaded
 * `report.docx.png` is stored with name `report.docx`, extension `png`,
 * mime `image/png`. So prefer the record's explicit `extension`, then a
 * confident MIME mapping; never parse the name here. Returns `undefined` when
 * nothing authoritative is available (FileIcon then falls back to the name).
 */
export function resolvePreviewIconExtension(
  recordDetails?: RecordDetailsResponse | null,
  mimeType?: string | null,
  /** The original file's type when the preview shows a conversion of it (a PPTX rendered as PDF). */
  sourceType?: string | null,
): string | undefined {
  if (sourceType) mimeType = sourceType;
  const fromRecord =
    recordDetails?.record?.fileRecord?.extension ||
    // some record shapes expose extension at the top level
    (recordDetails?.record as { extension?: string | null } | undefined)?.extension;
  if (fromRecord) return normalizeFileExtension(fromRecord);

  const mime = mimeType || recordDetails?.record?.mimeType || '';
  return (mime && getMimeTypeExtension(mime)) || undefined;
}

/**
 * Get file type category from file extension or mime type
 */
export function getFileType(fileName: string, _mimeType?: string): FileType {
  const ext = fileName.split('.').pop()?.toLowerCase() || '';
  
  // Images
  if (['jpg', 'jpeg', 'png', 'gif', 'svg', 'webp', 'bmp'].includes(ext)) {
    return 'image';
  }
  
  // PDFs
  if (ext === 'pdf') {
    return 'pdf';
  }
  
  // Documents
  if (['doc', 'docx', 'odt', 'rtf'].includes(ext)) {
    return 'document';
  }
  
  // Spreadsheets
  if (['xls', 'xlsx', 'csv', 'ods'].includes(ext)) {
    return 'spreadsheet';
  }
  
  // Presentations
  if (['ppt', 'pptx', 'odp'].includes(ext)) {
    return 'presentation';
  }
  
  // Code files
  if (['js', 'ts', 'jsx', 'tsx', 'py', 'java', 'cpp', 'c', 'go', 'rs', 'rb', 'php', 'html', 'css', 'json', 'xml', 'yaml', 'yml', 'md'].includes(ext)) {
    return 'code';
  }
  
  // Text files
  if (['txt', 'log'].includes(ext)) {
    return 'text';
  }
  
  return 'unknown';
}

/**
 * Records that need Record details instead of File details: connector records (their web icon leaves
 * PipesHub), non-file records, and any record with classification tags, which File details cannot show.
 */
export function isNonFileRecord(details?: RecordDetailsResponse | null): boolean {
  const record = details?.record;
  if (!record) return false;
  const hasTags = Object.values(details?.metadata ?? {}).some(
    (items) => Array.isArray(items) && items.some((i) => i?.name?.trim()),
  );
  return record.origin === 'CONNECTOR' || (!!record.recordType && record.recordType !== 'FILE') || hasTags;
}

/**
 * Get tab configuration based on source.
 *
 * The ``hideFileDetails`` option lets a specific preview invocation suppress
 * the "File Details" tab — e.g. chat-generated artifacts, which are not
 * backed by a KB record and have nothing meaningful to show there. Left
 * undefined / false, the tab is visible (existing behaviour).
 */
export function getTabsForSource(
  _source: FilePreviewSource,
  options: { hideFileDetails?: boolean; showRecordDetails?: boolean } = {}
): TabConfig[] {
  const { hideFileDetails = false, showRecordDetails = false } = options;
  return [
    { id: 'preview', label: 'Preview', visible: true },
    // Record details is a superset of File details, so it replaces it rather than repeating it.
    { id: 'file-details', label: 'File Details', visible: !hideFileDetails && !showRecordDetails },
    { id: 'record-details', label: 'Record details', visible: showRecordDetails },
  ];
}

/**
 * The tab to show once the visible tabs change. Details is requested before recordDetails loads,
 * so for a non-file record a vanished File details lands on Record details, not Preview.
 */
export function tabAfterTabsChange(active: FilePreviewTab, tabs: TabConfig[]): FilePreviewTab {
  const visible = (id: FilePreviewTab) => tabs.some((t) => t.id === id && t.visible);
  if (visible(active)) return active;
  return active === 'file-details' && visible('record-details') ? 'record-details' : 'preview';
}

/**
 * Trigger a browser download for the file currently shown in the preview.
 *
 * Prefers `blob` (set for renderers that consume binary data directly, e.g.
 * DOCX) and falls back to `url` (a blob URL created via `URL.createObjectURL`).
 * For blob inputs we create a fresh object URL and revoke it on the next
 * tick so we don't leak; we never revoke a caller-owned blob URL.
 */
export function downloadPreviewFile(input: {
  name: string;
  url?: string;
  blob?: Blob;
  /** Saves a different file than the loaded preview bytes (for example the original PPTX when the preview is a PDF conversion). */
  onDownload?: () => void;
}): void {
  const { name, url, blob, onDownload } = input;
  if (onDownload) {
    onDownload();
    return;
  }
  const href = blob ? URL.createObjectURL(blob) : url;
  if (!href) return;

  const a = document.createElement('a');
  a.href = href;
  a.download = name || 'download';
  a.rel = 'noopener';
  document.body.appendChild(a);
  a.click();
  a.remove();

  if (blob) {
    // Defer revoke so the browser has time to start the download.
    setTimeout(() => URL.revokeObjectURL(href), 0);
  }
}

/**
 * Format file size in human readable format
 */
export function formatFileSize(bytes: number): string {
  if (bytes === 0) return '0 Bytes';
  
  const k = 1024;
  const sizes = ['Bytes', 'KB', 'MB', 'GB', 'TB'];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  
  return `${parseFloat((bytes / Math.pow(k, i)).toFixed(2))} ${sizes[i]}`;
}

/**
 * Format date string
 */
export function formatDate(dateString: string): string {
  const date = new Date(dateString);
  return new Intl.DateTimeFormat(appLocale(), {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
  }).format(date);
}

/** What a record pushed as a list of blocks is stored as. */
const BLOCKS_MIME_TYPE = 'application/blocks';

/**
 * Whether a search result or a citation gets a Preview button: files do, web pages do not. A pushed record comes back
 * without its type, so its format stands in; a connector page in that format says itself that it has no preview.
 */
export function offersPreview(source: { recordType?: string; connector?: string; mimeType?: string; previewRenderable?: boolean }): boolean {
  if (source.connector?.toUpperCase() === 'WEB') return false;
  if (source.recordType) return source.recordType.toUpperCase() === 'FILE';
  return source.mimeType === BLOCKS_MIME_TYPE && source.previewRenderable === true;
}

/**
 * Determine renderer type based on MIME type and file extension
 */
export function getRendererType(mimeType: string, fileName: string): string {
  // Prefer MIME type over extension
  if (mimeType) {
    if (mimeType === 'application/pdf') return 'pdf';
    // Legacy Word binary (preview via PDF conversion or download fallback)
    if (mimeType === 'application/msword') return 'document';
    if (mimeType.startsWith('image/')) return 'image';
    if (mimeType.startsWith('video/')) return 'media';
    if (mimeType.startsWith('audio/')) return 'media';
    if (mimeType === 'text/markdown') return 'markdown';
    if (mimeType === BLOCKS_MIME_TYPE) return 'blocks'; // before the name: a session's `notes.md` is stored as blocks
    if (mimeType === 'text/html') return 'html'; // Rendered in sandboxed iframe, not as source code
    // Spreadsheets
    if (mimeType === 'text/csv') return 'spreadsheet';
    if (mimeType === 'application/vnd.ms-excel') return 'spreadsheet';
    if (mimeType === 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet') return 'spreadsheet';
    // JSON / YAML — not under the `text/` umbrella, so they need explicit
    // branches; the record name for KB uploads is stored without its
    // extension, so the extension-based fallback below can't catch these.
    if (mimeType === 'application/json') return 'text';
    if (['application/x-yaml', 'application/yaml', 'text/yaml', 'text/x-yaml'].includes(mimeType)) return 'text';
    // Word OOXML (.docx, .docm, .dotx)
    if (isOoxmlWordMime(mimeType)) return 'docx';
    // Citations / records sometimes use a bare extension token instead of a MIME string
    if (isBareWordOoxmlToken(mimeType)) return 'docx';
    // PowerPoint: only its server-side PDF conversion renders, and that arrives typed application/pdf
    // (resolvePreviewMimeAfterStream); the original file gets the download panel, not a PDF viewer.
    if (mimeType === 'application/vnd.ms-powerpoint') return 'document';
    if (mimeType === 'application/vnd.openxmlformats-officedocument.presentationml.presentation') return 'document';
    if (mimeType.startsWith('text/')) return 'text';
  }

  // Fallback to extension
  const ext = fileName.split('.').pop()?.toLowerCase() || '';

  // Images
  if (['.jpg', '.jpeg', '.png', '.gif', '.svg', '.webp', '.bmp', '.ico'].includes(`.${ext}`)) {
    return 'image';
  }

  // PDF
  if (ext === 'pdf') return 'pdf';

  // Markdown
  if (['.md', '.markdown', '.mdx'].includes(`.${ext}`)) return 'markdown';

  // HTML — rendered in sandboxed iframe via HtmlRenderer (not shown as source code)
  if (['.html', '.htm'].includes(`.${ext}`)) return 'html';

  // Code/Text
  if (['.txt', '.log', '.js', '.jsx', '.ts', '.tsx', '.py', '.java', '.c', '.cpp', '.h', '.hpp',
       '.cs', '.php', '.rb', '.go', '.rs', '.swift', '.kt', '.sh', '.bash', '.sql', '.yml', '.yaml',
       '.json', '.xml', '.css', '.scss', '.sass', '.less'].includes(`.${ext}`)) {
    return 'text';
  }

  // Video
  if (['.mp4', '.webm', '.ogg', '.mov', '.avi', '.mkv'].includes(`.${ext}`)) {
    return 'media';
  }

  // Audio
  if (['.mp3', '.wav', '.ogg', '.m4a', '.flac', '.aac'].includes(`.${ext}`)) {
    return 'media';
  }

  // Spreadsheets
  if (['.xls', '.xlsx', '.csv'].includes(`.${ext}`)) return 'spreadsheet';

  // Word documents (OOXML → client preview; legacy .doc → download or PDF after server conversion)
  if (['docx', 'docm', 'dotx'].includes(ext)) return 'docx';
  if (ext === 'doc') return 'document'; // Legacy binary unless stream was converted to PDF (see resolvePreviewMimeAfterStream)

  // PowerPoint the server did not convert (see the MIME branch above)
  if (['.ppt', '.pptx'].includes(`.${ext}`)) return 'document';

  return 'unknown';
}


/** MIME types for PowerPoint presentation files (.ppt, .pptx) */
export const PPT_MIME_TYPES = [
  'application/vnd.ms-powerpoint',
  'application/vnd.openxmlformats-officedocument.presentationml.presentation',
];

/** OOXML Word MIME type (.docx). */
export const DOCX_MIME_TYPE =
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document';

/** Other Word OOXML MIME types handled like .docx in the browser preview. */
const OOXML_WORD_MIME_TYPES: readonly string[] = [
  DOCX_MIME_TYPE,
  'application/vnd.ms-word.document.macroEnabled.12', // .docm
  'application/vnd.openxmlformats-officedocument.wordprocessingml.template', // .dotx
];

function isOoxmlWordMime(mimeType: string): boolean {
  return OOXML_WORD_MIME_TYPES.includes(mimeType);
}

/** Strips a leading dot and lowercases (handles API values like ".docx" or "DOCX"). */
export function normalizeFileExtension(ext?: string | null): string {
  if (!ext) return '';
  return ext.replace(/^\./, '').trim().toLowerCase();
}

/** Generic MIME types that carry no real type information — treat as "unknown". */
const GENERIC_MIME_TYPES: ReadonlySet<string> = new Set([
  'application/octet-stream',
  'application/binary',
  'binary/octet-stream',
]);

/**
 * Whether a MIME string is specific enough to be trusted over a file name when
 * resolving the file type. A real `type/subtype` (e.g. `application/pdf`,
 * `image/png`) is confident; bare extension tokens (no slash) and generic
 * octet-stream values are not.
 */
export function isConfidentMime(mimeType?: string | null): boolean {
  const mime = (mimeType || '').trim().toLowerCase();
  return mime.includes('/') && !GENERIC_MIME_TYPES.has(mime);
}

/**
 * Some APIs put a bare extension where a MIME string is expected (e.g. `"docx"`).
 * Treat those like OOXML Word for routing and blob hand-off.
 */
function isBareWordOoxmlToken(value: string): boolean {
  return ['docx', 'docm', 'dotx'].includes(normalizeFileExtension(value));
}

/**
 * Legacy binary Word (.doc). OOXML Word uses {@link DOCX_MIME_TYPE} or .docx/.docm/.dotx extensions.
 * Used to decide when to request server-side PDF conversion for preview (connectors that support it).
 */
export function isLegacyWordDocFile(mimeType?: string, fileName?: string): boolean {
  if (mimeType === 'application/msword') return true;
  // A confident, specific non-Word MIME is authoritative over a misleading name.
  if (isConfidentMime(mimeType)) return false;
  if (!fileName) return false;
  const ext = fileName.split('.').pop()?.toLowerCase() || '';
  return ext === 'doc';
}

/**
 * After `streamRecord`, align the MIME we pass to `getRendererType` with the actual response.
 * Fixes legacy `.doc` (and similar) previews when the backend returns a converted PDF blob while
 * record metadata still says `application/msword`.
 */
export function resolvePreviewMimeAfterStream(
  recordMime: string,
  fileName: string,
  blob: Blob,
  requestedPdfConversion: boolean,
): string {
  const base = (recordMime || '').trim();
  if (requestedPdfConversion && blob.type === 'application/pdf') {
    return 'application/pdf';
  }
  // Stream response Content-Type is authoritative when it names Word OOXML
  if (blob.type && isOoxmlWordMime(blob.type)) {
    return blob.type;
  }
  if (!base && blob.type) return blob.type;
  return base || blob.type || '';
}

/** Reason codes the connector service answers a failed server-side PDF conversion with. */
const PDF_CONVERSION_FAILURES: ReadonlySet<string> = new Set([
  'converter_unavailable',
  'conversion_failed',
  'conversion_timed_out',
]);

/** Whether a rejected stream request failed because the server could not convert the file to PDF. */
export function isPdfConversionFailure(error: unknown): boolean {
  const reasonCode = (
    error as { originalError?: { response?: { data?: { error?: { reasonCode?: unknown } } } } } | null
  )?.originalError?.response?.data?.error?.reasonCode;
  return typeof reasonCode === 'string' && PDF_CONVERSION_FAILURES.has(reasonCode);
}

type PreviewStreamOptions = {
  convertTo?: string;
  version?: number;
  suppressErrorToast?: boolean | ((error: ProcessedError) => boolean);
};

/**
 * Streams a record for the preview panel. Presentations and legacy .doc are asked for as a PDF;
 * when the server cannot convert them (no converter installed, or the conversion failed), the
 * original file is streamed instead, so the panel offers its download rather than a broken render.
 * `asPdf` says whether the blob is the conversion.
 */
export async function streamRecordForPreview(
  stream: (options?: PreviewStreamOptions) => Promise<Blob>,
  mimeType: string | undefined,
  fileName: string,
  options?: Omit<PreviewStreamOptions, 'convertTo'>,
): Promise<{ blob: Blob; asPdf: boolean }> {
  if (isPresentationFile(mimeType, fileName) || isLegacyWordDocFile(mimeType, fileName)) {
    const callerSuppress = options?.suppressErrorToast;
    try {
      const blob = await stream({
        ...options,
        convertTo: 'application/pdf',
        // The panel shows the download state itself; a toast on top would repeat it.
        suppressErrorToast: (error) =>
          isPdfConversionFailure(error) ||
          (typeof callerSuppress === 'function' ? callerSuppress(error) : !!callerSuppress),
      });
      return { blob, asPdf: true };
    } catch (error) {
      if (!isPdfConversionFailure(error)) throw error;
    }
  }
  return { blob: await stream(options), asPdf: false };
}

/**
 * {@link streamRecordForPreview} for callers that open a record through the record-content cache:
 * `acquire` opens one variant (null when the open was superseded). A presentation or legacy .doc
 * opens as a PDF, and as the original when the server cannot convert it.
 */
export async function acquireRecordForPreview<L>(
  acquire: (variant: 'pdf' | 'original') => Promise<L | null>,
  mimeType: string | undefined,
  fileName: string,
): Promise<{ lease: L; asPdf: boolean } | null> {
  if (isPresentationFile(mimeType, fileName) || isLegacyWordDocFile(mimeType, fileName)) {
    try {
      const lease = await acquire('pdf');
      return lease ? { lease, asPdf: true } : null;
    } catch (error) {
      if (!isPdfConversionFailure(error)) throw error;
    }
  }
  const lease = await acquire('original');
  return lease ? { lease, asPdf: false } : null;
}

/**
 * Checks whether a file is a PowerPoint presentation (PPT/PPTX) by MIME type or extension.
 * PPT/PPTX files require server-side conversion to PDF via the `convertTo=pdf` query param
 * on the streaming API before they can be previewed in the browser.
 */
export function isPresentationFile(mimeType?: string, fileName?: string): boolean {
  if (mimeType && PPT_MIME_TYPES.includes(mimeType)) return true;
  // A confident, specific non-PowerPoint MIME is authoritative — don't let a
  // misleading file name (e.g. "deck.pptx.pdf" stored as name "deck.pptx")
  // trigger a false positive.
  if (isConfidentMime(mimeType)) return false;
  if (fileName) {
    const ext = fileName.split('.').pop()?.toLowerCase();
    if (ext === 'ppt' || ext === 'pptx') return true;
  }
  return false;
}

/**
 * Checks whether a file is an OOXML Word doc (.docx / .docm / .dotx). DOCX is rendered client-side
 * by `docx-preview` directly from the in-memory Blob, so we skip `createObjectURL`
 * and the extra `fetch` round-trip the DOCX renderer would otherwise perform.
 *
 * @param extraExtensionHints — e.g. `fileRecord.extension` from record details (may include a leading dot).
 */
export function isDocxFile(
  mimeType?: string,
  fileName?: string,
  ...extraExtensionHints: Array<string | undefined | null>
): boolean {
  const mime = (mimeType || '').trim();
  if (mime && isOoxmlWordMime(mime)) return true;
  if (mime && isBareWordOoxmlToken(mime)) return true;

  // A confident, specific MIME (a real "type/subtype" that isn't generic) is
  // authoritative: it has already been checked against Word above, so it is NOT
  // a DOCX. Do not let a misleading file NAME override it — a record's name may
  // legitimately end in ".docx" while its real extension is something else
  // (e.g. an uploaded "report.docx.png" is stored as name "report.docx",
  // extension "png", mime "image/png").
  if (isConfidentMime(mime)) return false;

  const names = [fileName, ...extraExtensionHints];
  for (const raw of names) {
    if (!raw) continue;
    const extFromPath = raw.includes('.') ? (raw.split('.').pop() || '') : raw;
    if (isBareWordOoxmlToken(extFromPath)) return true;
    if (isBareWordOoxmlToken(normalizeFileExtension(raw))) return true;
  }
  return false;
}

/**
 * Determine if pagination controls should be visible
 */
export function shouldShowPagination(
  fileType: string,
  fileName: string,
  totalPages: number | null,
  isLoading: boolean,
  hasError: boolean
): PaginationVisibility {
  // Don't show during loading or error states
  if (isLoading) return { shouldShow: false, reason: 'loading' };
  if (hasError) return { shouldShow: false, reason: 'error' };

  // Only PDFs support pagination currently
  const rendererType = getRendererType(fileType, fileName);
  if (rendererType !== 'pdf') {
    return { shouldShow: false, reason: 'unsupported' };
  }

  // Show pagination for all PDFs (including single-page, to show "1 / 1")
  return { shouldShow: true };
}
