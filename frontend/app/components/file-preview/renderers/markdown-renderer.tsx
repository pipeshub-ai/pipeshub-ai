'use client';

import { useState, useEffect, useRef, useLayoutEffect, type ComponentType } from 'react';
import { Box, Flex, Text } from '@radix-ui/themes';
import { useThemeAppearance } from '@/app/components/theme-provider';
import ReactMarkdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeRaw from 'rehype-raw';
import rehypeSanitize from 'rehype-sanitize';
import type { Schema } from 'hast-util-sanitize';
import { rehypeSafeInlineStyle } from '@/lib/markdown/untrusted-html';
import { SafeMarkdownImage } from '@/app/components/ui/safe-markdown-image';
import { ANSWER_HTML_SCHEMA, markdownUrlTransform } from '@/lib/utils/image-url-policy';
import type { PreviewCitation } from '../types';
import { HL_BASE, useTextHighlighter } from '../use-text-highlighter';

/**
 * A previewed file is untrusted content like an agent answer, so it starts from the same base: pipeline
 * classes only, filtered inline styles, and only `<img src>` and `<a href>` carrying a URL (data: and blob:
 * images included; SafeMarkdownImage decides which ones load). Align, id, width and height come with the base.
 */
export const MARKDOWN_PREVIEW_SANITIZE_SCHEMA: Schema = ANSWER_HTML_SCHEMA;

/**
 * Whether a link leaves the preview for the web. The browser decides, not the spelling: it also takes
 * `https:/host` and `/\host` for web addresses.
 */
function opensWebAddress(href: string | undefined): boolean {
  if (!href) return false;
  try {
    const { protocol, origin } = new URL(href, window.location.href);
    return /^https?:$/.test(protocol) && (origin !== window.location.origin || /^\s*(?:https?:|[\\/]{2})/i.test(href));
  } catch {
    return false;
  }
}

/** The longest comfortable line of text; tables and code may be wider. */
const TEXT_MAX_WIDTH = '736px';

/**
 * Defined once: with new functions on each render React takes every block for another component, and builds the whole
 * page again. That drops the reader's selection and the citation highlights, and loads the images again.
 */
export const MARKDOWN_COMPONENTS: Components = {
  h1: ({ node: _node, ...props }) => (
    <h1 style={{ maxWidth: TEXT_MAX_WIDTH, fontSize: '32px', fontWeight: 700, marginBottom: 'var(--space-4)', color: 'var(--slate-12)' }} {...props} />
  ),
  h2: ({ node: _node, ...props }) => (
    <h2 style={{ maxWidth: TEXT_MAX_WIDTH, fontSize: '24px', fontWeight: 600, marginTop: 'var(--space-5)', marginBottom: 'var(--space-3)', color: 'var(--slate-12)' }} {...props} />
  ),
  h3: ({ node: _node, ...props }) => (
    <h3 style={{ maxWidth: TEXT_MAX_WIDTH, fontSize: '20px', fontWeight: 600, marginTop: 'var(--space-4)', marginBottom: 'var(--space-2)', color: 'var(--slate-12)' }} {...props} />
  ),
  h4: ({ node: _node, ...props }) => <h4 style={{ maxWidth: TEXT_MAX_WIDTH }} {...props} />,
  h5: ({ node: _node, ...props }) => <h5 style={{ maxWidth: TEXT_MAX_WIDTH }} {...props} />,
  h6: ({ node: _node, ...props }) => <h6 style={{ maxWidth: TEXT_MAX_WIDTH }} {...props} />,
  p: ({ node: _node, ...props }) => (
    <p style={{ maxWidth: TEXT_MAX_WIDTH, marginBottom: 'var(--space-3)', lineHeight: 1.6, color: 'var(--slate-11)' }} {...props} />
  ),
  // The file does not choose the window: one it names would get hold of this tab and could send it elsewhere.
  a: ({ node: _node, href, ...props }) => (
    <a
      href={href}
      style={{ color: 'var(--accent-11)', textDecoration: 'underline' }}
      {...props}
      {...(opensWebAddress(href) ? { target: '_blank', rel: 'noopener noreferrer' } : {})}
    />
  ),
  code: ({ node: _node, inline, ...props }: React.ComponentPropsWithoutRef<'code'> & { node?: unknown; inline?: boolean }) =>
    inline ? (
      <code style={{ backgroundColor: 'var(--slate-3)', padding: '2px 6px', borderRadius: 'var(--radius-1)', fontFamily: 'monospace', fontSize: '14px' }} {...props} />
    ) : (
      <code style={{ display: 'block', backgroundColor: 'var(--slate-3)', padding: 'var(--space-3)', borderRadius: 'var(--radius-2)', fontFamily: 'monospace', fontSize: '14px', overflow: 'auto' }} {...props} className={`keep-scrollbar ${props.className ?? ''}`} />
    ),
  ul: ({ node: _node, ...props }) => (
    <ul style={{ maxWidth: TEXT_MAX_WIDTH, marginLeft: 'var(--space-5)', marginBottom: 'var(--space-3)', lineHeight: 1.6 }} {...props} />
  ),
  ol: ({ node: _node, ...props }) => (
    <ol style={{ maxWidth: TEXT_MAX_WIDTH, marginLeft: 'var(--space-5)', marginBottom: 'var(--space-3)', lineHeight: 1.6 }} {...props} />
  ),
  blockquote: ({ node: _node, ...props }) => (
    <blockquote style={{ maxWidth: TEXT_MAX_WIDTH, borderLeft: '4px solid var(--slate-6)', paddingLeft: 'var(--space-3)', marginLeft: 0, marginBottom: 'var(--space-3)', color: 'var(--slate-11)', fontStyle: 'italic' }} {...props} />
  ),
  table: ({ node: _node, ...props }) => (
    <div className="keep-scrollbar" style={{ overflowX: 'auto', marginBottom: 'var(--space-3)' }}>
      <table style={{ width: '100%', borderCollapse: 'collapse', border: '1px solid var(--slate-6)' }} {...props} />
    </div>
  ),
  th: ({ node: _node, ...props }) => (
    <th style={{ backgroundColor: 'var(--slate-2)', padding: 'var(--space-2)', border: '1px solid var(--slate-6)', textAlign: 'left', fontWeight: 600 }} {...props} />
  ),
  td: ({ node: _node, ...props }) => (
    <td style={{ padding: 'var(--space-2)', border: '1px solid var(--slate-6)' }} {...props} />
  ),
  img: ({ node: _node, src, alt, width, height }) => (
    <SafeMarkdownImage
      src={src}
      alt={alt}
      width={width}
      height={height}
      style={{ maxWidth: '100%', height: 'auto', display: 'block', margin: '1em auto', borderRadius: 'var(--radius-2)' }}
    />
  ),
  pre: ({ node: _node, ...props }) => (
    <pre style={{ backgroundColor: 'var(--slate-3)', padding: 'var(--space-3)', borderRadius: 'var(--radius-2)', overflow: 'auto', marginBottom: 'var(--space-3)' }} {...props} className="keep-scrollbar" />
  ),
};

export interface MarkdownRendererProps {
  fileUrl: string;
  fileName: string;
  citations?: PreviewCitation[];
  activeCitationId?: string | null;
  /** Increments on every click on a citation, so a repeat click on the active one scrolls again. */
  citationClickVersion?: number;
  onHighlightClick?: (citationId: string) => void;
  /** Draws the file in place of the Markdown page, for a format that is not one Markdown document. Must be a stable component. */
  Page?: ComponentType<{ content: string }>;
}

export function MarkdownRenderer({ fileUrl, fileName: _fileName, citations, activeCitationId, citationClickVersion, onHighlightClick, Page }: MarkdownRendererProps) {
  const { appearance } = useThemeAppearance();
  const isDark = appearance === 'dark';
  const [content, setContent] = useState<string>('');
  /** The file `content` came from: while another one downloads, the page still shows the one before. */
  const [contentUrl, setContentUrl] = useState<string | null>(null);
  const showsFile = contentUrl === fileUrl;
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  /** True once ReactMarkdown has painted real block content (refs do not retrigger effects). */
  const [markdownDomReady, setMarkdownDomReady] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);
  const contentRenderedRef = useRef(false);
  const activeCitationIdRef = useRef<string | null | undefined>(activeCitationId);
  useLayoutEffect(() => {
    activeCitationIdRef.current = activeCitationId;
  }, [activeCitationId]);

  const { applyHighlights, clearHighlights, scrollToHighlight } = useTextHighlighter({
    citations,
    activeCitationId,
    onHighlightClick,
  });

  useEffect(() => {
    if (!fileUrl || fileUrl.trim() === '') {
      setError('File URL not available');
      setIsLoading(false);
      return;
    }

    let replaced = false;
    const fetchContent = async () => {
      try {
        const response = await fetch(fileUrl);
        if (!response.ok) {
          throw new Error('Failed to fetch markdown content');
        }
        const text = await response.text();
        if (replaced) return;
        setContent(text);
        setContentUrl(fileUrl);
        setError(null);
      } catch (err) {
        if (replaced) return;
        console.error('Error loading markdown file:', err);
        // eslint-disable-next-line api-errors/no-error-message-fallback -- native fetch of the file URL and local parsing; the caught value is an Error this code or the parser threw, not an API failure
        setError(err instanceof Error ? err.message : 'Failed to load file');
      } finally {
        if (!replaced) setIsLoading(false);
      }
    };

    fetchContent();
    return () => {
      replaced = true;
    };
  }, [fileUrl]);

  // MutationObserver: detect when ReactMarkdown has painted block content.
  // State `markdownDomReady` re-runs citation scroll/highlight effects (refs alone would not).
  useEffect(() => {
    if (!content || isLoading || !containerRef.current) return undefined;

    contentRenderedRef.current = false;
    setMarkdownDomReady(false);

    const markReady = () => {
      if (!contentRenderedRef.current) {
        contentRenderedRef.current = true;
        setMarkdownDomReady(true);
      }
    };

    const observer = new MutationObserver(() => {
      const hasContent = containerRef.current?.querySelector(
        'p, h1, h2, h3, h4, h5, h6, ul, ol, blockquote, table, pre'
      );

      if (hasContent && !contentRenderedRef.current) {
        observer.disconnect();
        markReady();
      }
    });

    observer.observe(containerRef.current, {
      childList: true,
      subtree: true,
    });

    const hasContent = containerRef.current.querySelector(
      'p, h1, h2, h3, h4, h5, h6, ul, ol, blockquote, table, pre'
    );
    if (hasContent) {
      observer.disconnect();
      markReady();
    }

    return () => {
      observer.disconnect();
      clearHighlights();
    };
  }, [content, isLoading, clearHighlights]);

  // Apply citation spans once the markdown DOM is ready (`useTextHighlighter` does real work in rAF), and again on the
  // page of another file: `markdownDomReady` stays true from the one before, so `showsFile` says whose page it is.
  useEffect(() => {
    if (!showsFile || !markdownDomReady || !containerRef.current || !citations?.length) return;
    applyHighlights(containerRef.current);
    return () => {
      clearHighlights();
    };
  }, [showsFile, markdownDomReady, content, citations, applyHighlights, clearHighlights]);

  // Scroll + active styling: defer like docx/pdf so highlights exist (applyHighlights is rAF-scheduled).
  useEffect(() => {
    if (!activeCitationId || !showsFile || !markdownDomReady || !citations?.length) return;
    if (!containerRef.current) return;

    const targetId = activeCitationId;
    const timeouts: ReturnType<typeof setTimeout>[] = [];
    let cancelled = false;

    const clearAll = () => {
      cancelled = true;
      for (const t of timeouts) clearTimeout(t);
      timeouts.length = 0;
    };

    const schedule = (fn: () => void, ms: number) => {
      const id = setTimeout(() => {
        if (cancelled) return;
        fn();
      }, ms);
      timeouts.push(id);
    };

    schedule(() => {
      if (activeCitationIdRef.current !== targetId) return;
      const root = containerRef.current;
      if (!root) return;
      // Only when there are none yet: making them again would drop the reader's text selection.
      if (!root.querySelector(`.${HL_BASE}`)) applyHighlights(root);

      const attemptScroll = (attempts: number) => {
        if (cancelled) return;
        if (activeCitationIdRef.current !== targetId) return;
        const r = containerRef.current;
        if (attempts <= 0 || !r) return;
        const el = r.querySelector(`.highlight-${CSS.escape(targetId)}`);
        if (el) {
          if (activeCitationIdRef.current !== targetId) return;
          scrollToHighlight(targetId, r);
        } else if (attempts > 1) {
          schedule(() => {
            if (activeCitationIdRef.current === targetId) {
              attemptScroll(attempts - 1);
            }
          }, 120);
        }
      };
      attemptScroll(12);
    }, 150);

    return clearAll;
  }, [activeCitationId, citationClickVersion, showsFile, markdownDomReady, content, scrollToHighlight, citations, applyHighlights]);

  if (isLoading) {
    return (
      <Flex align="center" justify="center" style={{ height: '100%', padding: 'var(--space-6)' }}>
        <Text size="2" color="gray">
          Loading markdown...
        </Text>
      </Flex>
    );
  }

  if (error) {
    return (
      <Flex direction="column" align="center" justify="center" gap="3" style={{ height: '100%', padding: 'var(--space-6)' }}>
        <span className="material-icons-outlined" style={{ fontSize: '48px', color: 'var(--red-11)' }}>
          error_outline
        </span>
        <Text size="3" weight="medium" color="red">
          {error}
        </Text>
      </Flex>
    );
  }

  return (
    <Box
      style={{
        width: '100%',
        height: '100%',
        overflow: 'auto',
        backgroundColor: 'var(--slate-2)',
        padding: 'var(--space-4)',
      }}
      className="file-preview-scroll-area keep-scrollbar"
    >
      <Box
        // Another file gets a page of its own: the highlighter has moved text around in this one.
        key={content}
        style={{
          backgroundColor: isDark ? 'var(--slate-2)' : 'white',
          borderRadius: 'var(--radius-3)',
          border: `1px solid ${isDark ? 'var(--slate-4)' : 'var(--slate-6)'}`,
          boxShadow: '0px 12px 32px -16px rgba(0, 0, 0, 0.06), 0px 8px 40px 0px rgba(0, 0, 0, 0.05)',
          padding: 'var(--space-6)',
          // As wide as its widest block, so a wide table uses the space beside the text before it scrolls sideways.
          boxSizing: 'border-box',
          width: 'fit-content',
          minWidth: 'min(100%, 800px)',
          maxWidth: '100%',
          margin: '0 auto',
        }}
        ref={containerRef}
      >
        {Page ? (
          <Page content={content} />
        ) : (
          <ReactMarkdown
            remarkPlugins={[remarkGfm]}
            rehypePlugins={[rehypeRaw, [rehypeSanitize, MARKDOWN_PREVIEW_SANITIZE_SCHEMA], rehypeSafeInlineStyle]}
            urlTransform={markdownUrlTransform}
            components={MARKDOWN_COMPONENTS}
          >
            {content}
          </ReactMarkdown>
        )}
      </Box>
    </Box>
  );
}
