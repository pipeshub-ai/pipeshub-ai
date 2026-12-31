'use client';

import type { RecordDetailsResponse } from '@/app/(main)/knowledge-base/types';
import type { RecordRangeSource } from '@/lib/record-content/pdf-range-transport';

/**
 * Source types that determine which tabs are available
 */
export type FilePreviewSource = 'collections' | 'all-records' | 'agents' | 'chat' | 'artifacts' | 'graph';

/**
 * Tab identifiers
 */
export type FilePreviewTab = 'preview' | 'file-details' | 'record-details';

/**
 * File type categories for determining preview renderer
 */
export type FileType = 
  | 'pdf'
  | 'image'
  | 'text'
  | 'document' // .doc, .docx
  | 'spreadsheet' // .xls, .xlsx
  | 'presentation' // .ppt, .pptx
  | 'code'
  | 'unknown';

/**
 * File details data structure
 */
export interface FileDetails {
  id: string;
  name: string;
  type: string; // MIME type
  url: string; // Blob URL or streaming URL
  size?: number;
  isLoading?: boolean; // Loading state
  error?: string; // Error message if loading failed
}

/**
 * Tab configuration based on source
 */
export interface TabConfig {
  id: FilePreviewTab;
  label: string;
  visible: boolean;
}

/**
 * Citation data for the preview citations panel.
 * A simplified, source-agnostic shape used by the file-preview layer.
 */
export interface PreviewCitation {
  /** Unique identifier */
  id: string;
  /** The cited text content / snippet */
  content: string;
  /** What the cited text is, e.g. "text" or "code" */
  blockType?: string;
  /** The same passage worded as the page shows it, looked for when `content` is not found as it is. */
  altContent?: string;
  /** Page numbers where the citation appears */
  pageNumbers?: number[];
  /** Block / paragraph numbers */
  paragraphNumbers?: number[];
  /** Bounding box for highlighting the cited region (normalized 0-1 coordinates) */
  boundingBox?: Array<{ x: number; y: number }>;
  /** Spreadsheet: the sheet the cited row is on, by name and by 1-based position. */
  sheetName?: string;
  sheetNum?: number;
  /** Presentation: the cited slide (1-based); the preview is the deck as a PDF, one page per slide. */
  slideNumber?: number;
}

/**
 * Props for file preview components
 */
export interface FilePreviewProps {
  /** Whether the sidebar is open */
  open?: boolean;
  
  /** Source context (determines which tabs are shown) */
  source: FilePreviewSource;
  
  /** File to preview */
  file: {
    id: string;
    name: string;
    url: string;
    type: string;
    /** The original file's type when `type` is a conversion of it (a PPTX previewed as PDF): the header badge shows this. */
    sourceType?: string;
    size?: number;
    /**
     * In-memory file data. Used by renderers that work better with a raw
     * Blob/ArrayBuffer than a blob URL (e.g. DOCX via `docx-preview`), which
     * avoids an unnecessary re-`fetch` on a `URL.createObjectURL` blob URL.
     */
    blob?: Blob;
    /** A large PDF read by byte ranges; `url` is empty. */
    rangeSource?: RecordRangeSource;
    /**
     * External URL for connector records (e.g. Jira ticket, Confluence page).
     * Used by UnknownPreview to open the source in a new browser tab.
     */
    webUrl?: string;
    /**
     * Whether a downloadable file is available for this record.
     * When false, the "Download File" button is hidden in UnknownPreview
     * (e.g. connector records that exist only as a web URL with no stored file).
     */
    previewRenderable?: boolean;
    /**
     * Artifact registry version currently loaded. Omitted for previews that
     * aren't version-tracked artifacts.
     */
    version?: number;
  };
  
  /** Initially active tab */
  defaultTab?: FilePreviewTab;
  
  /** Callback when sidebar open state changes */
  onOpenChange?: (open: boolean) => void;

  /** Callback when fullscreen preview closes */
  onClose?: () => void;

  /**
   * Fullscreen header: return to the docked / sidebar preview without closing the file
   * (pair with the sidebar’s “expand” / open_in_full control).
   */
  onExitFullscreen?: () => void;

  /** Callback when fullscreen toggle button is clicked */
  onToggleFullscreen?: () => void;

  /**
   * Start a chat scoped to the record being previewed. Omitted for previews
   * that are not a knowledge record (a citation or a generated artifact).
   */
  onChat?: () => void;

  /** Loading state */
  isLoading?: boolean;

  /**
   * Error from the upstream stream/fetch (e.g. `streamRecord` failure).
   * When set and `isLoading` is false, preview shells render an inline error
   * card instead of the file renderer — avoids a silent blank panel.
   */
  error?: string;
  
  /** Record details from API */
  recordDetails?: RecordDetailsResponse;

  /** Initial page to navigate to (e.g. from citation pageNum) */
  initialPage?: number;

  /** Bounding box for highlighting in PDF (normalized 0-1 coordinates) */
  highlightBox?: Array<{ x: number; y: number }>;

  /** Citations to display in the citations panel (omit or empty to hide panel) */
  citations?: PreviewCitation[];

  /**
   * Id of the citation the user clicked to open this preview.
   * Seeds the active citation in the panel so clicking `[2]` highlights
   * citation [2] even when multiple citations share the same page.
   */
  initialCitationId?: string;
  /** Increments on every jump within the shown record; makes the same citation twice navigate again. */
  jumpSeq?: number;

  /**
   * Hide the "File Details" tab. Used for previews that don't correspond
   * to a KB record (e.g. chat-generated artifacts) where the tab would
   * otherwise render an empty panel.
   */
  hideFileDetails?: boolean;

  /**
   * Show a "Download" button in the preview header that saves the
   * currently-loaded file (`file.blob` if present, otherwise `file.url`)
   * to disk using `file.name` as the suggested filename. Off by default
   * to keep behaviour stable for previews that don't expect it.
   */
  showDownload?: boolean;

  /**
   * When set, the Download button calls this instead of saving the loaded
   * preview bytes under `file.name`. Needed when those bytes were converted
   * for display (PPTX streamed as PDF) and the saved file must stay the original.
   */
  onDownload?: () => void;

  /**
   * Highest known version for `file` — enables the version-switcher header
   * control when greater than `file.version`. Omit (or equal to
   * `file.version`) to hide the dropdown affordance while still showing the
   * static "v{n}" badge.
   */
  latestVersion?: number;

  /**
   * Called with the chosen version number when the user picks a different
   * entry from the version switcher. Omit to disable the switcher entirely
   * even when `file.version`/`latestVersion` are set.
   */
  onVersionChange?: (version: number) => void | Promise<void>;

  /** True while a version switch triggered by `onVersionChange` is in flight. */
  isSwitchingVersion?: boolean;
}

/**
 * Pagination control interface
 */
export interface PaginationControls {
  currentPage: number;
  totalPages: number | null; // null during detection
  onPageChange: (page: number) => void;
  onTotalPagesDetected?: (totalPages: number) => void;
  /**
   * PDF-only: zoom level (0.5–2), matching the legacy viewer step behavior.
   * When omitted, the PDF fits the page width, never above scale 1, and reports that scale through `onScaleChange`.
   */
  scale?: number;
  onScaleChange?: (scale: number) => void;
}

export const PDF_ZOOM_MIN = 0.5;
export const PDF_ZOOM_MAX = 2.0;
export const PDF_ZOOM_STEP = 0.1;
export const PDF_ZOOM_PRECISION_FACTOR = 10;
export const PDF_ZOOM_DEFAULT = 1;

/**
 * Pagination visibility state
 */
export interface PaginationVisibility {
  shouldShow: boolean;
  reason?: 'loading' | 'single-page' | 'error' | 'unsupported';
}

/**
 * Props for preview renderers
 */
export interface FilePreviewRendererProps {
  fileUrl: string;
  fileName: string;
  fileType: string;
  /**
   * Optional in-memory Blob for the file. When provided, renderers that can
   * consume binary data directly (e.g. DOCX) use it instead of re-fetching
   * the `fileUrl`.
   */
  fileBlob?: Blob;
  /**
   * A large PDF opened by byte ranges: the PDF renderer reads only the pages shown through it, and `fileUrl`
   * may be empty.
   */
  rangeSource?: RecordRangeSource;
  pagination?: PaginationControls;
  /** Bounding box for highlighting in PDF (normalized 0-1 coordinates) */
  highlightBox?: Array<{ x: number; y: number }>;
  /** Page number on which to show the highlight overlay */
  highlightPage?: number;
  /** Citations for text-based highlighting in non-PDF renderers */
  citations?: PreviewCitation[];
  /** Currently active citation ID (for scroll-to / active styling) */
  activeCitationId?: string | null;
  /** Increments on every citation click (even same citation) — drives blink replay in PDFRenderer */
  citationClickVersion?: number;
  /** Called when user clicks a highlight span in the rendered content */
  onHighlightClick?: (citationId: string) => void;
  /**
   * External URL for connector records (e.g. Jira ticket, Confluence page).
   * Passed to UnknownPreview so the "Open in Browser" button links to the
   * source rather than the internal blob URL.
   */
  webUrl?: string;
  /**
   * Whether a downloadable file is available for this record.
   * When false, the "Download File" button is hidden in UnknownPreview
   * (e.g. connector records that exist only as a web URL with no stored file).
   */
  previewRenderable?: boolean;
}

/**
 * Props for PDF renderer
 */
export interface PDFRendererProps {
  fileUrl: string;
  fileName: string;
  /** Load the document by byte ranges through this transport instead of from `fileUrl`. */
  rangeSource?: RecordRangeSource;
  pagination?: PaginationControls;
  /** Bounding box for highlighting in PDF (normalized 0-1 coordinates) */
  highlightBox?: Array<{ x: number; y: number }>;
  /** Page number on which to show the highlight overlay */
  highlightPage?: number;
  /** Citations for highlighting in the PDF */
  citations?: PreviewCitation[];
  /** Currently active citation ID */
  activeCitationId?: string | null;
  /** Increments on every citation click (even same citation) — forces blink animation replay */
  citationClickVersion?: number;
  /** Called when user clicks a highlight in the PDF */
  onHighlightClick?: (citationId: string) => void;
}

/**
 * Props for text renderer
 */
export interface TextRendererProps {
  fileUrl: string;
  fileName: string;
  fileType?: string;
  pagination?: PaginationControls;
}
