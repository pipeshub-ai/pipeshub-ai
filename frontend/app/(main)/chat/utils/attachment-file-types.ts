/**
 * Chat composer attachment type allowlists and validators.
 * Kept separate from chat-input.tsx so unit tests can import without
 * pulling in the full React composer tree.
 */

export const SUPPORTED_FILE_TYPES = [
  'PDF',
  'PNG',
  'JPEG',
  'JPG',
  'TXT',
  'MD',
  'DOCX',
  'XLSX',
  'PPTX',
  'PPT',
  'CSV',
] as const;

export const ACCEPTED_MIME_TYPES: Record<string, string> = {
  'application/pdf': 'PDF',
  'image/png': 'PNG',
  'image/jpeg': 'JPEG',
  'image/jpg': 'JPEG',
  'text/plain': 'TXT',
  'text/markdown': 'MD',
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document': 'DOCX',
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': 'XLSX',
  'application/vnd.openxmlformats-officedocument.presentationml.presentation': 'PPTX',
  'application/vnd.ms-powerpoint': 'PPT',
  // What some browsers and apps label a .ppt with; the server stores it as application/vnd.ms-powerpoint.
  'application/x-mspowerpoint': 'PPT',
  'application/powerpoint': 'PPT',
  'application/x-ppt': 'PPT',
  'text/csv': 'CSV',
  'text/tab-separated-values': 'CSV',
};

/** Extension fallback when browsers leave `file.type` empty (common on Windows). */
export const ACCEPTED_EXTENSIONS = [
  'pdf',
  'png',
  'jpeg',
  'jpg',
  'txt',
  'md',
  'docx',
  'xlsx',
  'pptx',
  'ppt',
  'csv',
  'tsv',
] as const;

export const PASTE_MIME_TO_EXT: Record<string, string> = {
  'application/pdf': 'pdf',
  'image/png': 'png',
  'image/jpeg': 'jpg',
  'image/jpg': 'jpg',
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document': 'docx',
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': 'xlsx',
  'application/vnd.openxmlformats-officedocument.presentationml.presentation': 'pptx',
  'application/vnd.ms-powerpoint': 'ppt',
  'application/x-mspowerpoint': 'ppt',
  'application/powerpoint': 'ppt',
  'application/x-ppt': 'ppt',
  'text/csv': 'csv',
  'text/tab-separated-values': 'tsv',
  'text/plain': 'txt',
  'text/markdown': 'md',
};

/** Maximum size of one attachment that is not a presentation (5 MB). */
export const ATTACHMENT_DEFAULT_MAX_BYTES = 5 * 1024 * 1024;

/** A presentation carries its pictures and fonts, so it may be larger: the server's cap for .pptx and .ppt. */
export const PRESENTATION_MAX_BYTES = 25 * 1024 * 1024;

const PRESENTATION_TYPES = new Set<string>(['PPTX', 'PPT']);

/** The largest an attachment of this file's type may be, as the server enforces it. */
export function attachmentMaxBytes(file: Pick<File, 'type' | 'name'>): number {
  const ext = file.name.split('.').pop()?.toLowerCase() ?? '';
  const label = ACCEPTED_MIME_TYPES[file.type] ?? ext.toUpperCase();
  return PRESENTATION_TYPES.has(label) ? PRESENTATION_MAX_BYTES : ATTACHMENT_DEFAULT_MAX_BYTES;
}

const PRESENTATION_EXTENSIONS = new Set<string>(['pptx', 'ppt']);

export function isFileTypeSupported(file: Pick<File, 'type' | 'name'>): boolean {
  const label = Object.prototype.hasOwnProperty.call(ACCEPTED_MIME_TYPES, file.type)
    ? ACCEPTED_MIME_TYPES[file.type]
    : undefined;
  if (label && PRESENTATION_TYPES.has(label)) {
    // A browser labels a show (.pps) or a template (.pot) application/vnd.ms-powerpoint too; the server refuses those.
    const dot = file.name.lastIndexOf('.');
    return dot < 0 || PRESENTATION_EXTENSIONS.has(file.name.slice(dot + 1).toLowerCase());
  }
  if (label) return true;
  const ext = file.name.split('.').pop()?.toLowerCase() ?? '';
  return (ACCEPTED_EXTENSIONS as readonly string[]).includes(ext);
}

export function pasteFallbackExtension(file: Pick<File, 'type' | 'name'>): string {
  return (
    PASTE_MIME_TO_EXT[file.type]
    ?? file.name.split('.').pop()?.toLowerCase()
    ?? 'bin'
  );
}
