'use client';

import React, { useState, useEffect, useMemo, useRef, useLayoutEffect } from 'react';
import { withCurrentOrgId } from '@/lib/navigation';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import remarkMath from 'remark-math';
import rehypeRaw from 'rehype-raw';
import rehypeSanitize from 'rehype-sanitize';
import type { Schema } from 'hast-util-sanitize';
import type { PluggableList } from 'unified';
import 'katex/dist/katex.min.css';
import { Box, Button, Flex, Heading, Popover, Text } from '@radix-ui/themes';
import { oneLight, oneDark } from 'react-syntax-highlighter/dist/esm/styles/prism';
import { InlineCitationBadge, InlineCitationGroup } from './response-tabs/citations';
import type {
  CitationMaps,
  CitationCallbacks,
  CitationData,
} from './response-tabs/citations';
import { TableFullscreenWrapper } from './table-fullscreen-wrapper';
import { MermaidDiagram } from './mermaid-diagram';
import { CodeText, type CodeTheme } from './code-text';
import { WritingContext, WrittenBox } from './written-box';
import { parseCsvContent, parseCsvCellContent } from './csv-utils';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { touchTarget } from '@/app/components/ui/responsive';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { SafeMarkdownImage } from '@/app/components/ui/safe-markdown-image';
import { ANSWER_HTML_SCHEMA, markdownUrlTransform, rehypeStripStyleUrls } from '@/lib/utils/image-url-policy';
import { useThemeAppearance } from '@/app/components/theme-provider';
import { useTranslation } from 'react-i18next';
import { useCanHover } from '@/lib/hooks/use-can-hover';
import { useCopyText } from '@/lib/hooks/use-copy-text';
import type { Root, Blockquote } from 'mdast';
import { rehypeFormulas } from '../../utils/rehype-formulas';
import { codeOfBlock, partsOfBlock } from '../../utils/split-long-block';
import { splitMarkdownBlocks } from '../../utils/split-streaming-markdown';
import { useFramePacedText } from './use-frame-paced-text';
import { useStreamFade } from './use-stream-fade';
import { withoutUndefinedFootnotes } from '../../utils/repair-streaming-markdown';
import { downloadCode } from '../../utils/code-download';
import { downloadTableCsv, tableNodeToRows, type TableNode } from '../../utils/table-csv';
import {
  CHAT_LINK_STYLE,
  isRawUrlText,
  linkDataHost,
  linkWithoutData,
  shortLinkLabel,
} from '../../utils/link-label';
import { rehypeSafeInlineStyle } from '@/lib/markdown/untrusted-html';
import { ANSWER_INLINE_MARK } from '../../chat-extension';
import { chatExtension, chatSlots } from '@/config';

/**
 * Whether an answer's link goes somewhere: the web, mail, an app route or an anchor on the page. Anything else
 * (a sandbox path such as `out/report.pdf`) would resolve against the chat page, so it renders as text (CHAT-TL R2).
 */
export function isResolvableHref(href: string | undefined): href is string {
  return !!href && /^(https?:|mailto:|\/(?!\/)|#)/i.test(href);
}

/**
 * The rehype-sanitize schema for answers: the shared base (`ANSWER_HTML_SCHEMA`, built on the untrusted-HTML
 * schema), as it is.
 *
 * Pipeline order: rehypeRaw → rehypeSanitize → rehypeSafeInlineStyle → rehypeStripStyleUrls → rehypeFormulas (KaTeX)
 *
 * rehypeSanitize runs BEFORE KaTeX, so at sanitization time math nodes
 * are still plain `<code class="language-math">` elements — completely harmless.
 * KaTeX then converts them to its own HTML which is never sanitized.
 * This avoids having to allowlist the entire KaTeX SVG/MathML output surface.
 *
 * Raw HTML the LLM may embed (callouts, details/summary, styled spans) keeps only the classes the markdown
 * pipeline puts there and only safe inline styles. Dangerous constructs — <script>, on* event handlers,
 * javascript: URLs — remain blocked by the base schema, where only `<img src>` and `<a href>` carry a URL.
 * `data:`/`blob:` and held images are allowed for `src` only; `SafeMarkdownImage` decides which image URLs load.
 */
export const ANSWER_SANITIZE_SCHEMA: Schema = ANSWER_HTML_SCHEMA;

/**
 * Convert raw HTML <pre><code> blocks to markdown fenced code blocks.
 *
 * Why this is necessary
 * ---------------------
 * CommonMark type-1 HTML blocks (<pre>) are only recognised when the opening
 * tag appears at the start of a line with ≤3 spaces of indentation.  When the
 * LLM nests <pre><code> inside other HTML elements (e.g. <section>, <div>),
 * the tag is indented more than 3 spaces and is therefore NOT treated as a
 * type-1 block.  The parent type-6 block (<div>, <section>) terminates at the
 * first blank line — which is common inside multiline code examples — causing
 * the tail of the code to leak out as plain text, and the HTML source of the
 * <pre> opening tag to appear inside a code block.
 *
 * Converting to fenced blocks before remark sees the content eliminates both
 * problems:
 *  - fenced code blocks are immune to blank-line termination
 *  - our CodeBlock renderer handles them uniformly (syntax highlighting,
 *    consistent dark/light background via CSS variables)
 *
 * HTML entities (&lt; &gt; &amp; &quot; &#39;) inside the code are decoded
 * so they render as the original source characters.
 */
function preprocessHtmlCodeBlocks(content: string): string {
  return content.replace(
    // Match <pre ...><code ...>...</code></pre> regardless of indentation or
    // blank lines inside the code body.  The language class is captured from
    // class="language-xxx" on the <code> element when present.
    /<pre[^>]*>\s*<code((?:[^>]*)?)>([\s\S]*?)<\/code>\s*<\/pre>/g,
    (_m, codeAttrs: string, rawCode: string) => {
      // Extract language from class="... language-xxx ..." if present
      const langMatch = codeAttrs.match(/\blanguage-([\w-]+)/);
      const language = langMatch ? langMatch[1] : '';

      // Decode HTML entities in a single pass to prevent double-unescaping.
      // Chained .replace() calls are unsafe: decoding &amp; → & in one step
      // produces &quot; / &#39; / &lt; that subsequent steps would decode a
      // second time (e.g. &amp;quot; → &quot; → ").  A single regex with a
      // callback moves the scanner past each match so replacements are never
      // re-examined, making the result identical to one round of HTML decoding.
      const HTML_ENTITY_MAP: Record<string, string> = {
        amp: '&', lt: '<', gt: '>', quot: '"',
        apos: "'", '#39': "'", '#x27': "'", '#x2F': '/',
      };
      const decoded = rawCode.replace(
        /&(amp|lt|gt|quot|apos|#39|#x27|#x2F);/g,
        (_, entity: string) => HTML_ENTITY_MAP[entity] ?? `&${entity};`,
      );
      // Use enough backticks to avoid colliding with any backtick runs in code
      const maxRun = Math.max(2, ...[...decoded.matchAll(/`+/g)].map(m => m[0].length));
      const fence = '`'.repeat(maxRun + 1);

      // Double newlines (\n\n) are critical.  A single \n is NOT a blank line
      // and will not terminate a surrounding CommonMark type-6 HTML block
      // (e.g. <div>).  Inside an HTML block remark treats fenced markers as
      // raw text, which causes the ``` to appear literally in the output.
      // \n\n guarantees the fence starts in a fresh block context.
      return `\n\n${fence}${language}\n${decoded.trim()}\n${fence}\n\n`;
    }
  );
}

/**
 * Strip excess indentation from HTML tag lines so remark does not
 * misidentify them as indented code blocks.
 *
 * CommonMark rule: a line with ≥4 leading spaces is an indented code block.
 * When LLM output nests HTML inside other HTML (e.g. <section> inside <div>)
 * the inner tags are typically indented by 4–8 spaces.  After the outer
 * type-6 HTML block terminates at a blank line, those deeply-indented tag
 * lines are re-parsed as indented code blocks, causing raw HTML source to
 * appear inside `plaintext` code boxes.
 *
 * Fix: strip any run of ≥4 leading spaces from lines whose first non-space
 * character is `<` (open tag, close tag, or comment).  Lines that are actual
 * code (which never start with `<` unless they're HTML being written as
 * code) are unaffected.  Content inside fenced code blocks is fully
 * protected by the split-and-skip approach.
 */
function preprocessHtmlIndentation(content: string): string {
  // Fast-path: if no line in the entire string starts with ≥4 spaces followed
  // by `<`, there is nothing to do.  This makes the function a strict no-op for
  // pure markdown responses and avoids the expensive split-and-scan entirely.
  //
  // Known limitation: this function can break intentional markdown indented
  // code blocks that show HTML source, e.g.:
  //
  //     <div class="example">   ← 4-space indent = CommonMark indented code block
  //         <p>hello</p>
  //     </div>
  //
  // After this transform those lines lose their indentation and render as real
  // HTML instead of a code block.  Mitigation: LLMs virtually never use
  // indented code blocks (they prefer fenced blocks), so the risk is negligible.
  // If this ever becomes a real issue the fix is to require the line before the
  // indented `<` tag to also be a non-blank indented line (i.e. mid-block, not
  // the first line of an indented code block).
  if (!/^ {4,}<[!/a-zA-Z]/m.test(content)) return content;

  // Protect fenced code blocks — their content must not be de-indented.
  const parts = content.split(/(```[\s\S]*?```|~~~[\s\S]*?~~~)/g);
  return parts
    .map((part, i) => {
      if (i % 2 !== 0) return part; // inside fenced block — leave untouched
      // Remove ≥4 leading spaces from lines that begin an HTML tag or comment.
      return part.replace(/^( {4,})(<[!/a-zA-Z])/gm, '$2');
    })
    .join('');
}

/**
 * Convert LaTeX-style math delimiters to the dollar-sign notation that
 * remark-math v6 requires.  remark-math v6 deliberately dropped \( / \[ /
 * \] / \) support (they were ambiguous with backslash escapes in v5).
 *
 * Skips fenced code blocks, inline code spans, and markdown links/images
 * so we never mangle literal backslash sequences inside code examples or
 * escaped brackets inside link text (e.g. `[Title \[Subtitle\]](url)`).
 *
 *   \(...\)  →  $$...$$      (inline math; singleDollarTextMath is disabled
 *                             on remarkMath so currency amounts like $5 stay plain text)
 *   \[...\]  →  $$\n...\n$$  (display math)
 */
function preprocessMath(content: string): string {
  // Split on fenced code blocks (``` or ~~~), inline code spans (`...`),
  // and markdown links/images whose text may contain escaped brackets.
  // Without the link protection, \[text\] inside [link \[text\]](url)
  // would be misidentified as display math and converted to $$..$$,
  // completely breaking the link structure.
  // Even-indexed segments are outside protected spans; odd-indexed are inside.
  const parts = content.split(
    /(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`]*`|!?\[(?:[^\[\]\\]|\\.)*\]\([^)]*\))/g
  );
  return parts
    .map((part, i) => {
      if (i % 2 !== 0) return part; // inside protected span — leave untouched
      return part
        // Block math first (greedy order matters): \[ ... \]
        // Tempered greedy token stops at blank lines (paragraph breaks) so an
        // unclosed \[ never swallows subsequent paragraphs.
        .replace(/\\\[((?:(?!\n\n)[\s\S])*?)\\\]/g, (_m, math: string) => `$$\n${math.trim()}\n$$`)
        // Inline math: \( ... \)
        // Same paragraph-break guard — inline math must not span blank lines.
        // Double dollars (not single) because singleDollarTextMath is disabled
        // on remarkMath below to keep currency amounts like $1,234.56 as plain text.
        .replace(/\\\(((?:(?!\n\n)[\s\S])*?)\\\)/g, (_m, math: string) => `$$${math}$$`);
    })
    .join('');
}

/**
 * Remark plugin: detects > [!NOTE] / [!WARNING] / … blockquotes that LLMs
 * generate and adds the hast class properties that our blockquote renderer
 * looks for ('markdown-alert markdown-alert-{type}'). Also strips the
 * [!TYPE] prefix text so it doesn't appear in the callout body.
 *
 * Works at the mdast level — before any React rendering — so it's fully
 * reliable regardless of how children are structured downstream.
 */
function remarkCallouts() {
  // Match ANY [!IDENTIFIER] pattern — not limited to known types.
  // Unknown types still get stripped + tagged; Callout renders them with a
  // generic neutral style (same approach as Claude and Notion).
  const PATTERN = /^\[!([A-Z][A-Z0-9_-]*)\]\s*/i;

  function walk(node: Root | Blockquote | { type: string; children?: unknown[] }) {
    if (node.type === 'blockquote') {
      const bq = node as Blockquote;
      const firstPara = bq.children[0];
      if (firstPara?.type === 'paragraph') {
        const firstText = (firstPara as { children: Array<{ type: string; value?: string }> }).children[0];
        if (firstText?.type === 'text' && firstText.value) {
          const m = firstText.value.match(PATTERN);
          if (m) {
            const alertType = m[1].toLowerCase();
            // Strip prefix from text
            firstText.value = firstText.value.slice(m[0].length).trimStart();
            // If the first paragraph is now empty, remove it
            const paraChildren = (firstPara as { children: unknown[] }).children;
            if (firstText.value === '' && paraChildren.length === 1) {
              bq.children.shift();
            }
            // Attach hast class so our blockquote renderer picks it up.
            // Append rather than overwrite so other plugins' classes are preserved.
            const data = bq.data ?? (bq.data = {});
            const hProps = ((data as Record<string, unknown>).hProperties ?? {}) as Record<string, unknown>;
            const existing = Array.isArray(hProps.className)
              ? hProps.className
              : typeof hProps.className === 'string' ? [hProps.className] : [];
            hProps.className = [...existing, 'markdown-alert', `markdown-alert-${alertType}`];
            (data as Record<string, unknown>).hProperties = hProps;
          }
        }
      }
    }
    if ('children' in node && Array.isArray(node.children)) {
      for (const child of node.children) walk(child as typeof node);
    }
  }

  return (tree: Root) => walk(tree);
}

// Hoisted to module scope so react-markdown (which re-runs its unified
// pipeline whenever any prop's identity changes, not just `children`) sees a
// stable `remarkPlugins` / `rehypePlugins` reference across every render
// instead of a fresh array literal each time.
const REMARK_PLUGINS: PluggableList = [
  remarkGfm,
  [remarkMath, { singleDollarTextMath: false }],
  remarkCallouts,
];
// Sanitizing runs before KaTeX, so math is still a plain `<code class="language-math">`
// when checked and KaTeX's own output never needs allowlisting.
const REHYPE_PLUGINS: PluggableList = [
  rehypeRaw,
  [rehypeSanitize, ANSWER_SANITIZE_SCHEMA],
  rehypeSafeInlineStyle,
  rehypeStripStyleUrls,
  rehypeFormulas,
];

/** For a part of a block that goes into another's list or table: the line breaks around it are left out. */
const REHYPE_PLUGINS_FOR_REST: PluggableList = [
  ...REHYPE_PLUGINS,
  () => (tree: { children: { type: string }[] }) => {
    tree.children = tree.children.filter((node) => node.type === 'element');
  },
];

interface AnswerContentProps {
  content: string;
  citationMaps?: CitationMaps;
  citationCallbacks?: CitationCallbacks;
  /** The answer is still being written: it carries the typing caret. */
  isStreaming?: boolean;
}

export interface CitationMatch {
  chunkIndex: number;
  citation?: CitationData;
  index: number;
  length: number;
  key: string;
}

/** Recursively extract plain text from any React node (used for clipboard copy). */
function extractNodeText(node: React.ReactNode): string {
  if (typeof node === 'string') return node;
  if (typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(extractNodeText).join('');
  if (React.isValidElement(node)) {
    const el = node as React.ReactElement<{ children?: React.ReactNode }>;
    return extractNodeText(el.props?.children);
  }
  return '';
}

// ── Callouts ────────────────────────────────────────────────────────────────

type CalloutVariant = {
  icon: string;
  label: string;
  lightAccent: string; lightBg: string; lightBorder: string;
  darkAccent: string;  darkBg: string;  darkBorder: string;
};

// Known callout types. For any unrecognised [!TYPE], Callout falls back to
// '_default' and uses the raw type string (capitalised) as the label —
// matching how Claude and Notion render unknown alert types.
const CALLOUT_VARIANTS: Record<string, CalloutVariant> = {
  // GitHub / GFM spec
  note:      { icon: 'info',          label: 'Note',      lightAccent: '#0969da', lightBg: 'rgba(9,105,218,.08)',   lightBorder: 'rgba(9,105,218,.25)',   darkAccent: '#4493f8', darkBg: 'rgba(68,147,248,.1)',   darkBorder: 'rgba(68,147,248,.3)'   },
  tip:       { icon: 'lightbulb',     label: 'Tip',       lightAccent: '#1a7f37', lightBg: 'rgba(26,127,55,.08)',   lightBorder: 'rgba(26,127,55,.25)',   darkAccent: '#3fb950', darkBg: 'rgba(63,185,80,.1)',    darkBorder: 'rgba(63,185,80,.3)'    },
  important: { icon: 'priority_high', label: 'Important', lightAccent: '#8250df', lightBg: 'rgba(130,80,223,.08)',  lightBorder: 'rgba(130,80,223,.25)',  darkAccent: '#d2a8ff', darkBg: 'rgba(210,168,255,.1)',  darkBorder: 'rgba(210,168,255,.3)'  },
  warning:   { icon: 'warning',       label: 'Warning',   lightAccent: '#9a6700', lightBg: 'rgba(154,103,0,.08)',   lightBorder: 'rgba(154,103,0,.25)',   darkAccent: '#d29922', darkBg: 'rgba(210,153,34,.1)',   darkBorder: 'rgba(210,153,34,.3)'   },
  caution:   { icon: 'error',         label: 'Caution',   lightAccent: '#d1242f', lightBg: 'rgba(209,36,47,.08)',   lightBorder: 'rgba(209,36,47,.25)',   darkAccent: '#f85149', darkBg: 'rgba(248,81,73,.1)',    darkBorder: 'rgba(248,81,73,.3)'    },
  // Common aliases used by Obsidian, Notion, and various LLMs
  info:      { icon: 'info',          label: 'Info',      lightAccent: '#0969da', lightBg: 'rgba(9,105,218,.08)',   lightBorder: 'rgba(9,105,218,.25)',   darkAccent: '#4493f8', darkBg: 'rgba(68,147,248,.1)',   darkBorder: 'rgba(68,147,248,.3)'   },
  success:   { icon: 'check_circle',  label: 'Success',   lightAccent: '#1a7f37', lightBg: 'rgba(26,127,55,.08)',   lightBorder: 'rgba(26,127,55,.25)',   darkAccent: '#3fb950', darkBg: 'rgba(63,185,80,.1)',    darkBorder: 'rgba(63,185,80,.3)'    },
  danger:    { icon: 'error',         label: 'Danger',    lightAccent: '#d1242f', lightBg: 'rgba(209,36,47,.08)',   lightBorder: 'rgba(209,36,47,.25)',   darkAccent: '#f85149', darkBg: 'rgba(248,81,73,.1)',    darkBorder: 'rgba(248,81,73,.3)'    },
  error:     { icon: 'cancel',        label: 'Error',     lightAccent: '#d1242f', lightBg: 'rgba(209,36,47,.08)',   lightBorder: 'rgba(209,36,47,.25)',   darkAccent: '#f85149', darkBg: 'rgba(248,81,73,.1)',    darkBorder: 'rgba(248,81,73,.3)'    },
  question:  { icon: 'help',          label: 'Question',  lightAccent: '#8250df', lightBg: 'rgba(130,80,223,.08)',  lightBorder: 'rgba(130,80,223,.25)',  darkAccent: '#d2a8ff', darkBg: 'rgba(210,168,255,.1)',  darkBorder: 'rgba(210,168,255,.3)'  },
  bug:       { icon: 'bug_report',    label: 'Bug',       lightAccent: '#d1242f', lightBg: 'rgba(209,36,47,.08)',   lightBorder: 'rgba(209,36,47,.25)',   darkAccent: '#f85149', darkBg: 'rgba(248,81,73,.1)',    darkBorder: 'rgba(248,81,73,.3)'    },
  example:   { icon: 'code',          label: 'Example',   lightAccent: '#8250df', lightBg: 'rgba(130,80,223,.08)',  lightBorder: 'rgba(130,80,223,.25)',  darkAccent: '#d2a8ff', darkBg: 'rgba(210,168,255,.1)',  darkBorder: 'rgba(210,168,255,.3)'  },
  abstract:  { icon: 'description',  label: 'Abstract',  lightAccent: '#0969da', lightBg: 'rgba(9,105,218,.08)',   lightBorder: 'rgba(9,105,218,.25)',   darkAccent: '#4493f8', darkBg: 'rgba(68,147,248,.1)',   darkBorder: 'rgba(68,147,248,.3)'   },
  summary:   { icon: 'summarize',     label: 'Summary',   lightAccent: '#0969da', lightBg: 'rgba(9,105,218,.08)',   lightBorder: 'rgba(9,105,218,.25)',   darkAccent: '#4493f8', darkBg: 'rgba(68,147,248,.1)',   darkBorder: 'rgba(68,147,248,.3)'   },
  quote:     { icon: 'format_quote',  label: 'Quote',     lightAccent: '#57606a', lightBg: 'rgba(87,96,106,.08)',   lightBorder: 'rgba(87,96,106,.25)',   darkAccent: '#8b949e', darkBg: 'rgba(139,148,158,.1)',  darkBorder: 'rgba(139,148,158,.3)'  },
  // Generic neutral fallback — used for any unrecognised [!TYPE]
  _default:  { icon: 'info',          label: '',          lightAccent: '#57606a', lightBg: 'rgba(87,96,106,.08)',   lightBorder: 'rgba(87,96,106,.25)',   darkAccent: '#8b949e', darkBg: 'rgba(139,148,158,.1)',  darkBorder: 'rgba(139,148,158,.3)'  },
};

function Callout({ type, children }: { type: string; children?: React.ReactNode }) {
  const { appearance } = useThemeAppearance();
  const isDark = appearance === 'dark';
  const key = type.toLowerCase();
  const v = CALLOUT_VARIANTS[key] ?? CALLOUT_VARIANTS._default;
  // For unknown types use the raw type string, capitalised (e.g. "DANGER" → "Danger")
  const label = v.label || (type.charAt(0).toUpperCase() + type.slice(1).toLowerCase());
  const accent = isDark ? v.darkAccent : v.lightAccent;
  const bg     = isDark ? v.darkBg     : v.lightBg;
  const border = isDark ? v.darkBorder : v.lightBorder;

  // remark-gfm v4 injects a <p class="markdown-alert-title"> as the first child;
  // we render our own title row, so skip it.
  const content = React.Children.toArray(children).filter((child) => {
    if (!React.isValidElement(child)) return true;
    return !(child.props as { className?: string }).className?.includes('markdown-alert-title');
  });

  return (
    <Box
      style={{
        margin: 'var(--space-3) 0',
        padding: 'var(--space-3) var(--space-4)',
        borderRadius: 'var(--radius-2)',
        border: `1px solid ${border}`,
        borderLeft: `4px solid ${accent}`,
        backgroundColor: bg,
      }}
    >
      <Flex align="center" gap="2" style={{ marginBottom: content.length ? 'var(--space-2)' : 0 }}>
        <MaterialIcon name={v.icon} size={15} color={accent} />
        <Text size="2" weight="bold" style={{ color: accent }}>{label}</Text>
      </Flex>
      <Box style={{ color: 'var(--slate-12)', fontSize: '14px', lineHeight: 1.6 }}>
        {content}
      </Box>
    </Box>
  );
}

// ── Anchor headings ──────────────────────────────────────────────────────────

function slugify(text: string): string {
  return text.toLowerCase().replace(/[^\w\s-]/g, '').replace(/[\s_]+/g, '-').replace(/^-+|-+$/g, '');
}

/**
 * The trail's narration (the base map) sets every heading as a 14/20 section
 * heading and its text at 14/22. The answer itself (`withAnswerProse`) uses
 * the document scale below: 28, 24, 20, 18, 16 and 14px headings, 14px
 * paragraphs on a 1.6 line and list items on a 1.7 line.
 */
const ANSWER_LINE_HEIGHT = 'calc(var(--line-height-2) + var(--space-1) / 2)';
/** A list item's text starts where the design's bullet row puts it: 51px in from the column. */
const LIST_INDENT = 'calc(var(--space-7) + var(--space-3) - var(--space-1) / 4)';
const SECTION_HEADING_STYLE: React.CSSProperties = {
  marginTop: 'var(--space-5)',
  marginBottom: 'var(--space-2)',
};

type HeadingLevel = 1 | 2 | 3 | 4 | 5 | 6;
/**
 * Below the 20px question, so an answer's heading never reads as the next question: h1 18px and h2 16px, then h3 to
 * h6 at body size, told apart by weight.
 */
const ANSWER_HEADING_SIZES: Record<HeadingLevel, '4' | '3' | '2'> = {
  1: '4', 2: '3', 3: '2', 4: '2', 5: '2', 6: '2',
};
/** h1 and h2 are semibold, as the design's answer headings; h3 to h6 are bold at 14px. */
const ANSWER_HEADING_SEMIBOLD: Partial<Record<HeadingLevel, true>> = { 1: true, 2: true };
/** A top-level heading is ruled off under its text; the others step down in space above and below. */
const ANSWER_HEADING_STYLES: Record<HeadingLevel, React.CSSProperties> = {
  1: { marginTop: 'var(--space-5)', marginBottom: 'var(--space-3)', paddingBottom: 'var(--space-2)', borderBottom: '1px solid var(--border-default)' },
  2: { marginTop: 'var(--space-4)', marginBottom: 'var(--space-2)' },
  3: { marginTop: 'var(--space-3)', marginBottom: 'var(--space-2)' },
  4: { marginTop: 'var(--space-3)', marginBottom: 'var(--space-1)' },
  5: { marginTop: 'var(--space-2)', marginBottom: 'var(--space-1)' },
  6: { marginTop: 'var(--space-2)', marginBottom: 'var(--space-1)' },
};

/** An h1 without its rule: the padding above the rule goes with it. */
const UNRULED: React.CSSProperties = { borderBottom: undefined, paddingBottom: undefined };

function AnchorHeading({
  level,
  inAnswer = false,
  ruled = true,
  children,
}: {
  level: HeadingLevel;
  /** The answer's own heading, on the document scale; otherwise a 14px section heading. */
  inAnswer?: boolean;
  /** False for an h1 that opens the answer: the line under the question already separates the two. */
  ruled?: boolean;
  children?: React.ReactNode;
}) {
  const [showAnchor, setShowAnchor] = useState(false);
  const canHover = useCanHover();
  const id = slugify(extractNodeText(children));
  const Tag = `h${level}` as 'h1' | 'h2' | 'h3' | 'h4' | 'h5' | 'h6';
  const heading = (
    <Tag
      id={id || undefined}
      style={{
        ...(inAnswer ? ANSWER_HEADING_STYLES[level] : SECTION_HEADING_STYLE),
        ...(inAnswer && !ruled ? UNRULED : {}),
        ...(inAnswer && ANSWER_HEADING_SEMIBOLD[level] ? { fontWeight: 600 } : {}),
        color: 'var(--text-primary)',
        position: 'relative',
        cursor: 'default',
      }}
      onMouseEnter={() => setShowAnchor(true)}
      onMouseLeave={() => setShowAnchor(false)}
    >
      {children}
      {id && (
        <a
          href={`#${id}`}
          aria-label={`Link to section`}
          style={{
            marginLeft: '8px',
            opacity: showAnchor || !canHover ? 0.55 : 0,
            transition: 'opacity 0.15s ease',
            color: 'var(--slate-11)',
            textDecoration: 'none',
            fontWeight: 400,
            fontSize: '0.75em',
          }}
        >
          #
        </a>
      )}
    </Tag>
  );
  return inAnswer ? (
    <Heading asChild size={ANSWER_HEADING_SIZES[level]} weight={ANSWER_HEADING_SEMIBOLD[level] ? undefined : 'bold'}>
      {heading}
    </Heading>
  ) : (
    <Text asChild size="2" weight="bold">
      {heading}
    </Text>
  );
}

/** Table row with a subtle hover highlight. */
function TableRow({ children }: { children?: React.ReactNode }) {
  const [isHovered, setIsHovered] = useState(false);
  return (
    <tr
      onMouseEnter={() => setIsHovered(true)}
      onMouseLeave={() => setIsHovered(false)}
      style={{
        backgroundColor: isHovered ? 'var(--slate-3)' : 'transparent',
        transition: 'background-color 0.12s ease',
      }}
    >
      {children}
    </tr>
  );
}

function MarkdownImage({ src, alt }: { src?: string | Blob; alt?: string }) {
  return (
    <Box as="span" style={{ margin: 'var(--space-3) 0', textAlign: 'center', display: 'block' }}>
      <SafeMarkdownImage
        src={src}
        alt={alt}
        style={{
          maxWidth: '100%',
          height: 'auto',
          borderRadius: 'var(--radius-2)',
          border: '1px solid var(--slate-5)',
          display: 'inline-block',
        }}
      />
      {alt && (
        <Text
          size="1"
          as="span"
          style={{ color: 'var(--slate-11)', marginTop: 'var(--space-1)', fontStyle: 'italic', display: 'block' }}
        >
          {alt}
        </Text>
      )}
    </Box>
  );
}

/**
 * A link to another site whose address carries data (SEC-EG-09). The visible
 * link points at the address without that data, so a middle-click or a copied
 * address leaks nothing; following the full address takes a confirm that names
 * the receiving host.
 */
function DataLink({ href, host, children }: { href: string; host: string; children?: React.ReactNode }) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const [open, setOpen] = useState(false);
  const target = isMobile ? { minHeight: 44 } : undefined;

  return (
    <Popover.Root open={open} onOpenChange={setOpen}>
      <Popover.Trigger>
        <a
          href={linkWithoutData(href)}
          title={t('chatStream.linkDataHint', { host })}
          data-link-carries-data=""
          onClick={(event) => {
            event.preventDefault();
            setOpen(true);
          }}
          style={{ ...CHAT_LINK_STYLE, fontSize: 'inherit', cursor: 'pointer' }}
        >
          {children}
          <span aria-hidden="true" style={{ marginLeft: 2, verticalAlign: 'middle' }}>
            <MaterialIcon name="output" size={12} color="var(--accent-11)" />
          </span>
        </a>
      </Popover.Trigger>
      <Popover.Content size="1" maxWidth="320px" side="top" align="start">
        <Flex direction="column" gap="2">
          <Text size="2" weight="bold">{t('chatStream.linkDataTitle')}</Text>
          <Text size="1" style={{ color: 'var(--slate-11)' }}>
            {t('chatStream.linkDataBody', { host })}
          </Text>
          <Flex gap="2" justify="end">
            <Popover.Close>
              <Button type="button" size="1" variant="soft" color="gray" style={target}>
                {t('action.cancel')}
              </Button>
            </Popover.Close>
            <Button asChild size="1" style={target}>
              <a href={href} target="_blank" rel="noopener noreferrer" onClick={() => setOpen(false)}>
                {t('chatStream.linkDataOpen')}
              </a>
            </Button>
          </Flex>
        </Flex>
      </Popover.Content>
    </Popover.Root>
  );
}

/** An icon-and-text button in a code block's header bar. `active` shows the confirmed state. */
function CodeHeaderButton({
  icon,
  label,
  active = false,
  onClick,
}: {
  icon: string;
  label: string;
  active?: boolean;
  onClick: () => void;
}) {
  const [isHovered, setIsHovered] = useState(false);
  const isMobile = useIsMobile();
  const color = active ? 'var(--accent-11)' : 'var(--slate-11)';

  return (
    <button
      type="button"
      onClick={onClick}
      onMouseEnter={() => setIsHovered(true)}
      onMouseLeave={() => setIsHovered(false)}
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        justifyContent: 'center',
        gap: '4px',
        background: isHovered ? 'var(--slate-4)' : 'transparent',
        border: 'none',
        cursor: 'pointer',
        padding: '3px 8px',
        borderRadius: 'var(--radius-1)',
        fontFamily: 'inherit',
        color,
        transition: 'background 0.15s ease, color 0.15s ease',
        ...touchTarget(isMobile),
      }}
    >
      <MaterialIcon name={icon} size={13} color={color} />
      <Text size="1" style={{ color: 'inherit' }}>
        {label}
      </Text>
    </button>
  );
}

const CODE_LIGHT = oneLight as CodeTheme;
const CODE_DARK = oneDark as CodeTheme;

/**
 * Fenced code block with a header bar (language label + download and copy buttons)
 * and syntax-highlighted body that adapts to light / dark theme.
 */
export function CodeBlock({
  language,
  codeText,
  maxHeight = '480px',
  style,
  actions = true,
}: {
  language: string;
  codeText: string;
  maxHeight?: string;
  style?: React.CSSProperties;
  /** Show the download and copy buttons. */
  actions?: boolean;
}) {
  const { copied, copy } = useCopyText();
  const { appearance } = useThemeAppearance();
  const theme = appearance === 'dark' ? CODE_DARK : CODE_LIGHT;
  const { t } = useTranslation();

  // CSS variables resolve light/dark automatically — no manual isDark checks needed.
  const headerBg = 'var(--slate-2)';
  const headerBorder = 'var(--slate-6)';
  const bodyBg = 'var(--slate-1)';
  const labelColor = 'var(--slate-11)';

  return (
    <Box
      style={{
        marginBottom: 'var(--space-3)',
        borderRadius: 'var(--radius-2)',
        overflow: 'hidden',
        border: `1px solid ${headerBorder}`,
        ...style,
      }}
    >
      {/* Header bar */}
      <Flex
        justify="between"
        align="center"
        style={{
          padding: '6px 12px',
          backgroundColor: headerBg,
          borderBottom: `1px solid ${headerBorder}`,
        }}
      >
        <Text
          size="1"
          style={{
            color: labelColor,
            fontFamily: 'monospace',
            letterSpacing: '0.04em',
            textTransform: 'lowercase',
            fontWeight: 500,
          }}
        >
          {language || 'text'}
        </Text>
        {actions && (
          <Flex align="center" gap="1">
            <CodeHeaderButton
              icon="download"
              label={t('action.download')}
              onClick={() => downloadCode(codeText, language)}
            />
            <CodeHeaderButton
              icon={copied ? 'check' : 'content_copy'}
              label={copied ? t('chatStream.copiedCode') : t('chatStream.copyCode')}
              active={copied}
              onClick={() => void copy(codeText)}
            />
          </Flex>
        )}
      </Flex>

      {/* Syntax-highlighted code body */}
      <WrittenBox
        className="no-scrollbar"
        style={{
          backgroundColor: bodyBg,
          overflowX: 'auto',
          overflowY: 'auto',
          maxHeight,
        }}
      >
        <pre
          style={{
            ...theme['pre[class*="language-"]'],
            margin: 0,
            padding: '16px',
            background: bodyBg,
            fontSize: '13px',
            lineHeight: 1.7,
            fontFamily: '"Fira Code", "Cascadia Code", Consolas, "Courier New", monospace',
          }}
        >
          <code style={{ whiteSpace: 'pre', fontFamily: 'inherit', fontSize: 'inherit' }}>
            <CodeText text={codeText} language={language} theme={theme} />
          </code>
        </pre>
      </WrittenBox>
    </Box>
  );
}

/**
 * Emit either an InlineCitationGroup (2+ consecutive same-record markers) or an
 * InlineCitationBadge (single marker) for a run of citation matches.
 */
export function emitRun(
  run: CitationMatch[],
  citationCallbacks?: CitationCallbacks,
): React.ReactNode {
  if (run.length >= 2 && run.every((m) => m.citation)) {
    return (
      <InlineCitationGroup
        key={`cite-group-${run[0].key}`}
        items={run.map((m) => ({
          chunkIndex: m.chunkIndex,
          occurrenceKey: m.key,
          citation: m.citation as CitationData,
        }))}
        callbacks={citationCallbacks}
      />
    );
  }

  const only = run[0];
  return (
    <InlineCitationBadge
      key={`cite-${only.key}`}
      chunkIndex={only.chunkIndex}
      occurrenceKey={only.key}
      citation={only.citation}
      callbacks={citationCallbacks}
    />
  );
}

/**
 * Parse a single text string, replacing `[N]` markers with citation components.
 * Consecutive markers pointing at the same recordId — separated only by
 * whitespace — are collapsed into a single InlineCitationGroup.
 */
export function parseInlineCitations(
  text: string,
  citationMaps?: CitationMaps,
  citationCallbacks?: CitationCallbacks,
): React.ReactNode[] {
  const citationRegex = /\[{1,2}(\d+)\]{1,2}/g;
  const parts: React.ReactNode[] = [];

  const matches: CitationMatch[] = [];
  let m: RegExpExecArray | null;
  while ((m = citationRegex.exec(text)) !== null) {
    const chunkIndex = parseInt(m[1], 10);
    const citationId = citationMaps?.citationsOrder[chunkIndex];
    const citation = citationId ? citationMaps?.citations[citationId] : undefined;
    matches.push({
      chunkIndex,
      citation,
      index: m.index,
      length: m[0].length,
      key: `${m.index}-${chunkIndex}`,
    });
  }

  if (matches.length === 0) {
    return [text];
  }

  let cursor = 0;
  let i = 0;
  while (i < matches.length) {
    const runStart = matches[i];

    // Emit any plain text before this run starts
    if (runStart.index > cursor) {
      parts.push(text.slice(cursor, runStart.index));
    }

    // Build a run of consecutive markers sharing a recordId, separated only
    // by whitespace. Single markers (or markers whose citation data isn't
    // loaded yet) form runs of length 1.
    const run: CitationMatch[] = [runStart];
    const anchorRecordId = runStart.citation?.recordId;

    if (anchorRecordId) {
      while (i + 1 < matches.length) {
        const prev = run[run.length - 1];
        const next = matches[i + 1];
        const nextRecordId = next.citation?.recordId;
        if (!nextRecordId || nextRecordId !== anchorRecordId) break;

        const gap = text.slice(prev.index + prev.length, next.index);
        // Only whitespace between markers counts as "adjacent"
        if (gap.length > 0 && !/^\s*$/.test(gap)) break;

        run.push(next);
        i += 1;
      }
    }

    const runEnd = run[run.length - 1];
    let afterIndex = runEnd.index + runEnd.length;

    // Emit the run, then handle punctuation-swap on the last marker so
    // "reports[1][2]." reads as "reports. [group]"
    const runNode = emitRun(run, citationCallbacks);
    const nextChar = text[afterIndex];
    if (nextChar && /^[.!?;:,]/.test(nextChar)) {
      // "dollars [1]." is written with a space before the marker: the stop goes against the word, not after the space.
      const before = parts[parts.length - 1];
      if (typeof before === 'string' && /\s$/.test(before)) parts[parts.length - 1] = before.replace(/[ \t]+$/, '');
      parts.push(nextChar);
      parts.push(runNode);
      afterIndex += 1;
    } else {
      parts.push(runNode);
    }

    cursor = afterIndex;
    i += 1;
  }

  if (cursor < text.length) {
    parts.push(text.slice(cursor));
  }

  return parts.length > 0 ? parts : [text];
}

/** Text the chat extension marked (`answer.toMarkdown`) goes to its `AnswerInlineText`; the rest stays as it is. */
function withInlineText(nodes: React.ReactNode[]): React.ReactNode[] {
  return nodes.map((node, i) =>
    typeof node === 'string' && node.includes(ANSWER_INLINE_MARK) ? (
      <chatSlots.AnswerInlineText key={`inline-${i}`} text={node} />
    ) : (
      node
    ),
  );
}

/**
 * Recursively walk React children, replacing `[N]` citations in any string segments.
 */
export function processChildren(
  children: React.ReactNode,
  citationMaps?: CitationMaps,
  citationCallbacks?: CitationCallbacks,
): React.ReactNode {
  if (typeof children === 'string') {
    return withInlineText(parseInlineCitations(children, citationMaps, citationCallbacks));
  }

  if (Array.isArray(children)) {
    return children.map((child, i) => {
      if (typeof child === 'string') {
        const parsed = withInlineText(parseInlineCitations(child, citationMaps, citationCallbacks));
        // Wrap in a fragment with key if we produced multiple nodes
        return parsed.length === 1 ? parsed[0] : <React.Fragment key={i}>{parsed}</React.Fragment>;
      }
      return child;
    });
  }

  return children;
}

/** Paragraph and list item spacing a renderer may set; the base map's values are the trail narration's. */
type ProseSpacing = {
  lineHeight?: React.CSSProperties['lineHeight'];
  marginBottom?: React.CSSProperties['marginBottom'];
};

export function createMarkdownComponents(
  citationMapsRef: React.MutableRefObject<CitationMaps | undefined>,
  citationCallbacksRef: React.MutableRefObject<CitationCallbacks | undefined>,
) {
  const heading = (level: HeadingLevel) =>
    function MarkdownHeading({ children }: { children?: React.ReactNode }) {
      return <AnchorHeading level={level}>{children}</AnchorHeading>;
    };
  return {
    h1: heading(1),
    h2: heading(2),
    h3: heading(3),
    h4: heading(4),
    h5: heading(5),
    h6: heading(6),
    p: ({ children, lineHeight = ANSWER_LINE_HEIGHT, marginBottom = 'var(--space-4)' }: { children?: React.ReactNode } & ProseSpacing) => (
      <Text size="2" as="div" style={{ marginBottom, lineHeight, color: 'var(--text-primary)' }}>
        {processChildren(children, citationMapsRef.current, citationCallbacksRef.current)}
      </Text>
    ),
    ul: ({ children, className }: { children?: React.ReactNode; className?: string }) => (
      <ul
        style={{
          paddingLeft: LIST_INDENT,
          marginTop: 0,
          marginBottom: 'var(--space-4)',
          listStyleType: className?.includes('contains-task-list') ? 'none' : 'disc',
        }}
      >
        {children}
      </ul>
    ),
    ol: ({ children }: { children?: React.ReactNode }) => (
      <ol
        style={{
          paddingLeft: LIST_INDENT,
          marginTop: 0,
          marginBottom: 'var(--space-4)',
          listStyleType: 'decimal',
        }}
      >
        {children}
      </ol>
    ),
    li: ({
      children,
      className,
      lineHeight = ANSWER_LINE_HEIGHT,
      marginBottom = 'var(--space-2)',
    }: { children?: React.ReactNode; className?: string } & ProseSpacing) => {
      const isTask = className?.includes('task-list-item');
      return (
        <li
          style={{
            marginBottom,
            lineHeight,
            color: 'var(--text-primary)',
            fontSize: 'var(--font-size-2)',
            listStyleType: isTask ? 'none' : undefined,
            display: isTask ? 'flex' : undefined,
            alignItems: isTask ? 'flex-start' : undefined,
            gap: isTask ? '6px' : undefined,
          }}
        >
          {processChildren(children, citationMapsRef.current, citationCallbacksRef.current)}
        </li>
      );
    },
    input: ({ type, checked }: { type?: string; checked?: boolean }) => {
      if (type === 'checkbox') {
        return (
          <span
            aria-checked={checked}
            role="checkbox"
            style={{
              display: 'inline-flex',
              width: '15px',
              height: '15px',
              minWidth: '15px',
              borderRadius: '3px',
              border: `1.5px solid ${checked ? 'var(--accent-9)' : 'var(--slate-7)'}`,
              backgroundColor: checked ? 'var(--accent-9)' : 'transparent',
              alignItems: 'center',
              justifyContent: 'center',
              marginTop: '3px',
              cursor: 'default',
              flexShrink: 0,
              transition: 'background-color 0.1s ease, border-color 0.1s ease',
            }}
          >
            {checked && <MaterialIcon name="check" size={10} color="white" />}
          </span>
        );
      }
      return null;
    },
    strong: ({ children }: { children?: React.ReactNode }) => (
      <Text weight="bold" style={{ color: 'var(--text-primary)' }}>
        {processChildren(children, citationMapsRef.current, citationCallbacksRef.current)}
      </Text>
    ),
    em: ({ children }: { children?: React.ReactNode }) => (
      <Text style={{ fontStyle: 'italic' }}>
        {processChildren(children, citationMapsRef.current, citationCallbacksRef.current)}
      </Text>
    ),
    code: ({ children }: { children?: React.ReactNode }) => (
      <code
        style={{
          background: 'var(--fill-hover)',
          border: '1px solid var(--gray-6)',
          color: 'var(--text-primary)',
          fontWeight: 400,
          padding: '1px 5px',
          borderRadius: '4px',
          fontFamily: '"Fira Code", "Cascadia Code", Consolas, "Courier New", monospace',
          fontSize: '0.83em',
          lineHeight: 1.6,
          verticalAlign: 'middle',
          whiteSpace: 'pre-wrap',
          letterSpacing: '0.01em',
          wordBreak: 'break-word',
        }}
      >
        {children}
      </code>
    ),
    pre: ({ children }: { children?: React.ReactNode }) => {
      // Detect fenced code blocks by inspecting the inner <code> element
      if (React.isValidElement(children)) {
        const codeEl = children as React.ReactElement<{
          className?: string;
          children?: React.ReactNode;
        }>;
        const lang = typeof codeEl.props?.className === 'string' ? codeEl.props.className : '';

        // ```mermaid — render as an interactive SVG diagram
        if (lang.includes('language-mermaid')) {
          const chartText =
            typeof codeEl.props?.children === 'string' ? codeEl.props.children.trim() : '';
          if (chartText) {
            return <MermaidDiagram chart={chartText} />;
          }
        }

        // ```csv — render as a proper table
        if (lang.includes('language-csv')) {
          const csvText =
            typeof codeEl.props?.children === 'string' ? codeEl.props.children : '';
          if (csvText.trim()) {
            const rows = parseCsvContent(csvText);
            if (rows.length >= 1) {
              const [header, ...dataRows] = rows;
              return (
                <TableFullscreenWrapper onDownloadCsv={() => downloadTableCsv(rows)}>
                  <Box
                    data-table-scroll-area
                    style={{
                      overflowX: 'auto',
                      overflowY: 'auto',
                      maxHeight: 'var(--table-wrapper-max-height, 55vh)',
                      borderRadius: 'var(--radius-2)',
                      border: '1px solid var(--slate-6)',
                    }}
                  >
                    <table
                      style={{
                        minWidth: 'max-content',
                        width: '100%',
                        borderCollapse: 'collapse',
                        fontSize: 'var(--font-size-2)',
                        tableLayout: 'auto',
                      }}
                    >
                      <thead style={{ backgroundColor: 'var(--slate-3)' }}>
                        <tr style={{ borderBottom: '1px solid var(--slate-6)' }}>
                          {header.map((cell, i) => (
                            <th
                              key={i}
                              style={{
                                padding: 'var(--space-2) var(--space-3)',
                                textAlign: 'left',
                                fontWeight: 600,
                                color: 'var(--slate-12)',
                                maxWidth: 'var(--table-cell-max-width, 350px)',
                                wordBreak: 'break-word',
                                overflowWrap: 'anywhere',
                                position: 'sticky',
                                top: 0,
                                zIndex: 2,
                                backgroundColor: 'var(--slate-3)',
                                boxShadow: '0 1px 0 var(--slate-6)',
                              }}
                            >
                              <Text size="2" weight="bold">
                                {parseCsvCellContent(
                                  cell,
                                  citationMapsRef.current,
                                  citationCallbacksRef.current,
                                )}
                              </Text>
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {dataRows.map((row, rowIdx) => (
                          <tr
                            key={rowIdx}
                            style={{ borderBottom: '1px solid var(--slate-6)' }}
                          >
                            {row.map((cell, cellIdx) => (
                              <td
                                key={cellIdx}
                                style={{
                                  padding: 'var(--space-2) var(--space-3)',
                                  color: 'var(--slate-12)',
                                  lineHeight: 1.5,
                                  maxWidth: 'var(--table-cell-max-width, 350px)',
                                  wordBreak: 'break-word',
                                  overflowWrap: 'anywhere',
                                }}
                              >
                                <Text size="2">
                                  {parseCsvCellContent(
                                    cell,
                                    citationMapsRef.current,
                                    citationCallbacksRef.current,
                                  )}
                                </Text>
                              </td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </Box>
                </TableFullscreenWrapper>
              );
            }
          }
        }

        // All other fenced code blocks — render with header + copy button
        const rawCode =
          typeof codeEl.props?.children === 'string'
            ? codeEl.props.children
            : extractNodeText(codeEl.props?.children);
        const language = lang.replace('language-', '');
        return <CodeBlock language={language} codeText={rawCode} />;
      }

      // Fallback for bare <pre> without a <code> child (rare)
      return (
        <pre
          className="no-scrollbar"
          style={{
            backgroundColor: 'var(--slate-2)',
            padding: 'var(--space-4)',
            borderRadius: 'var(--radius-2)',
            overflowX: 'auto',
            overflowY: 'auto',
            marginBottom: 'var(--space-3)',
            maxHeight: '420px',
            border: '1px solid var(--slate-5)',
            color: 'var(--slate-12)',
            fontFamily: '"Fira Code", "Cascadia Code", Consolas, "Courier New", monospace',
            fontSize: '13px',
            lineHeight: 1.7,
          }}
        >
          {children}
        </pre>
      );
    },
    blockquote: ({ children, className }: { children?: React.ReactNode; className?: string }) => {
      // remarkCallouts plugin adds 'markdown-alert markdown-alert-{type}' class.
      // Extract type dynamically — never limit to a fixed list.
      if (className?.includes('markdown-alert')) {
        const m = className.match(/markdown-alert-([a-z][a-z0-9_-]*)/i);
        const type = m ? m[1] : '_default';
        return <Callout type={type}>{children}</Callout>;
      }
      return (
        <blockquote
          style={{
            borderLeft: '3px solid var(--accent-9)',
            paddingLeft: 'var(--space-3)',
            marginLeft: 0,
            marginTop: 'var(--space-1)',
            marginBottom: 'var(--space-3)',
            color: 'var(--slate-11)',
            fontSize: 'var(--font-size-2)',
            lineHeight: 1.6,
          }}
        >
          {children}
        </blockquote>
      );
    },
    del: ({ children }: { children?: React.ReactNode }) => (
      <del>{children}</del>
    ),
    hr: () => (
      <hr
        style={{
          border: 'none',
          borderTop: '1px solid var(--slate-5)',
          margin: 'var(--space-4) 0',
        }}
      />
    ),
    img: ({ src, alt }: { src?: string | Blob; alt?: string }) => (
      <MarkdownImage src={src} alt={alt} />
    ),
    a: ({ href, children }: { href?: string; children?: React.ReactNode }) => {
      // CHAT-TL R2: an answer may link only what resolves; a sandbox path stays text.
      if (!isResolvableHref(href)) {
        return <>{processChildren(children, citationMapsRef.current, citationCallbacksRef.current)}</>;
      }
      // A pasted or autolinked URL reads as its short name (#123 for a pull request); written link text is kept.
      const raw = typeof children === 'string' && isRawUrlText(children, href);
      const label = raw
        ? shortLinkLabel(href)
        : processChildren(children, citationMapsRef.current, citationCallbacksRef.current);
      const dataHost = linkDataHost(href, window.location.origin);
      if (dataHost) {
        return <DataLink href={href} host={dataHost}>{label}</DataLink>;
      }
      return (
        <a
          href={withCurrentOrgId(href)}
          target="_blank"
          rel="noopener noreferrer"
          title={raw ? href : undefined}
          // Inherit so links in headings keep heading size (not body font-size-2).
          style={{ ...CHAT_LINK_STYLE, fontSize: 'inherit' }}
        >
          {label}
        </a>
      );
    },
    // `later`: the parts of a long table after its first (`partsOfBlock`), each with the table's head again.
    table: ({ children, node, later }: { children?: React.ReactNode; node?: TableNode; later?: React.RefObject<(TableNode | undefined)[]> }) => (
      <TableFullscreenWrapper
        onDownloadCsv={() => downloadTableCsv([...tableNodeToRows(node), ...(later?.current ?? []).flatMap((part) => tableNodeToRows(part).slice(1))])}
      >
        <WrittenBox
          data-table-scroll-area
          style={{
            overflowX: 'auto',
            overflowY: 'auto',
            maxHeight: 'var(--table-wrapper-max-height, 55vh)',
            borderRadius: 'var(--radius-2)',
            border: '1px solid var(--slate-5)',
          }}
        >
          <table
            style={{
              minWidth: 'max-content',
              width: '100%',
              borderCollapse: 'collapse',
              fontSize: 'var(--font-size-2)',
              tableLayout: 'auto',
            }}
          >
            {children}
          </table>
        </WrittenBox>
      </TableFullscreenWrapper>
    ),
    thead: ({ children }: { children?: React.ReactNode }) => (
      <thead
        style={{
          backgroundColor: 'var(--slate-4)',
          borderBottom: '1px solid var(--slate-6)',
        }}
      >
        {children}
      </thead>
    ),
    tbody: ({ children }: { children?: React.ReactNode }) => (
      <tbody>{children}</tbody>
    ),
    tr: ({ children }: { children?: React.ReactNode }) => (
      <TableRow>{children}</TableRow>
    ),
    th: ({ children }: { children?: React.ReactNode }) => (
      <th
        style={{
          padding: '8px 12px',
          textAlign: 'left',
          fontWeight: 600,
          color: 'var(--slate-11)',
          maxWidth: 'var(--table-cell-max-width, 320px)',
          position: 'sticky',
          top: 0,
          zIndex: 2,
          backgroundColor: 'var(--slate-4)',
          fontSize: '11px',
          letterSpacing: '0.06em',
          textTransform: 'uppercase',
          whiteSpace: 'nowrap',
          borderRight: '1px solid var(--slate-5)',
          borderBottom: '2px solid var(--slate-6)',
        }}
      >
        {processChildren(children, citationMapsRef.current, citationCallbacksRef.current)}
      </th>
    ),
    td: ({ children }: { children?: React.ReactNode }) => (
      <td
        style={{
          padding: '7px 12px',
          color: 'var(--slate-12)',
          lineHeight: 1.6,
          maxWidth: 'var(--table-cell-max-width, 320px)',
          wordBreak: 'break-word',
          overflowWrap: 'anywhere',
          fontSize: '13px',
          verticalAlign: 'middle',
          borderBottom: '1px solid var(--slate-5)',
          borderRight: '1px solid var(--slate-5)',
        }}
      >
        {processChildren(children, citationMapsRef.current, citationCallbacksRef.current)}
      </td>
    ),
  };
}

/**
 * The answer's first block: an h1 on the answer's first line has no rule under it, as the line under the question
 * already separates the two. Every later h1 keeps its rule. Leading blank lines are dropped before the split, so the
 * first block's line 1 is the answer's.
 */
function withOpeningHeading(components: ReturnType<typeof withAnswerProse>): ReturnType<typeof withAnswerProse> {
  return {
    ...components,
    h1: function OpeningHeading({ children, node }: { children?: React.ReactNode; node?: { position?: { start: { line: number } } } }) {
      return (
        <AnchorHeading level={1} inAnswer ruled={node?.position?.start.line !== 1}>
          {children}
        </AnchorHeading>
      );
    },
  };
}

/** A list in the answer: the browser's own bullets and numbers, the text 16px in from the column. */
function answerListStyle(listStyleType: 'disc' | 'decimal' | 'none'): React.CSSProperties {
  return { paddingLeft: 'var(--space-4)', marginBottom: 'var(--space-3)', listStyleType };
}

/**
 * The answer's own headings, paragraphs and lists: headings on a document scale from 28px down to 14px, 14px text on
 * a 1.6 line (1.7 in a list item) and the browser's own list markers. Inline code, quotes, tables and code blocks are
 * the base map's. The trail's narration renders markdown with the base map and keeps its look.
 */
function withAnswerProse(base: ReturnType<typeof createMarkdownComponents>) {
  const BaseParagraph = base.p;
  const BaseItem = base.li;
  const heading = (level: HeadingLevel) =>
    function AnswerHeading({ children }: { children?: React.ReactNode }) {
      return (
        <AnchorHeading level={level} inAnswer>
          {children}
        </AnchorHeading>
      );
    };
  return {
    ...base,
    h1: heading(1),
    h2: heading(2),
    h3: heading(3),
    h4: heading(4),
    h5: heading(5),
    h6: heading(6),
    p: (props: { children?: React.ReactNode }) => (
      <BaseParagraph {...props} lineHeight={1.6} marginBottom="var(--space-3)" />
    ),
    li: (props: { children?: React.ReactNode; className?: string }) => (
      <BaseItem {...props} lineHeight={1.7} marginBottom="var(--space-1)" />
    ),
    // `start` keeps a list that begins past 1 counting from its own number.
    ol: ({ children, start }: { children?: React.ReactNode; start?: number }) => (
      <ol start={start} style={answerListStyle('decimal')}>
        {children}
      </ol>
    ),
    ul: ({ children, className }: { children?: React.ReactNode; className?: string }) => (
      <ul style={answerListStyle(className?.includes('contains-task-list') ? 'none' : 'disc')}>{children}</ul>
    ),
  };
}

interface MarkdownBlockProps {
  source: string;
  components: ReturnType<typeof createMarkdownComponents>;
  /**
   * Not read directly by this component — `components`' closures (p, td,
   * a, …) pull citation data from a ref that `AnswerContent` keeps fresh on
   * every render. This prop exists purely so `React.memo` below invalidates
   * the block when it changes: citation data for a `[N]` marker can arrive
   * on a LATER SSE flush than the block's own text (the citation batch and
   * the text chunk that references it don't always land in the same
   * flush), so a block whose `source` string hasn't changed still needs to
   * re-render once new citation data lands for it.
   */
  citationMaps: CitationMaps | undefined;
  /** It goes into the list or table of the block's first part. */
  rest?: boolean;
}

function MarkdownBlockImpl({ source, components, rest }: MarkdownBlockProps) {
  const code = codeOfBlock(source);
  if (code) {
    const { pre: Pre } = components;
    // As the pipeline returns it, key included: the code keeps its box when text comes in right under its last line.
    return (
      <>
        <Pre key="pre-0">
          <code className={code.language ? `language-${code.language}` : undefined}>{code.text}</code>
        </Pre>
      </>
    );
  }
  return ReactMarkdown({
    children: source,
    remarkPlugins: REMARK_PLUGINS,
    rehypePlugins: rest ? REHYPE_PLUGINS_FOR_REST : REHYPE_PLUGINS,
    urlTransform: markdownUrlTransform,
    components,
  });
}

/**
 * Each block gets its own memoized react-markdown instance. While streaming,
 * every already-settled block (all but the one still growing) bails out of
 * `React.memo` entirely — skipping unified's parse → transform → render
 * pipeline — instead of every block re-parsing the whole answer on every
 * SSE flush. When the saved answer takes over, only blocks whose text or
 * citations changed are drawn again; none is mounted afresh.
 */
const MarkdownBlock = React.memo(
  MarkdownBlockImpl,
  (prev, next) =>
    prev.source === next.source &&
    prev.components === next.components &&
    prev.citationMaps === next.citationMaps,
);

/** The parts of a list or table after its first (`partsOfBlock`), for that one to draw in its own list or table. */
const RestOfBlock = React.createContext<React.ReactNode>(null);
/** The parts of a table as parsed, by their place in it: its CSV has the rows of all. */
interface TablePlace {
  nodes: React.MutableRefObject<(TableNode | undefined)[]>;
  index: number;
}
const TablePlaceContext = React.createContext<TablePlace | null>(null);

type AnswerComponents = ReturnType<typeof createMarkdownComponents>;
type ListProps = React.PropsWithChildren<{ className?: string; start?: number; node?: { position?: { start: { offset?: number } } } }>;
/** The list or table that is the block, not one inside an item of it. */
const isBlock = (node: ListProps['node']) => node?.position?.start.offset === 0;
type TableProps = React.PropsWithChildren<{ node?: TableNode & ListProps['node'] }>;

function Rest() {
  return <>{React.useContext(RestOfBlock)}</>;
}

/** `components` for a block's first part: its list or table holds the other parts' items or rows too. */
function withRest(components: AnswerComponents): AnswerComponents {
  const { ul: List, ol: Numbered, table: Table } = components;
  return {
    ...components,
    ul: ({ children, node, ...props }: ListProps) => <List {...props}>{children}{isBlock(node) && <Rest />}</List>,
    ol: ({ children, node, ...props }: ListProps) => <Numbered {...props}>{children}{isBlock(node) && <Rest />}</Numbered>,
    table: function FirstOfTable({ children, node }: TableProps) {
      const place = React.useContext(TablePlaceContext);
      return isBlock(node) ? <Table node={node} later={place?.nodes}>{children}<Rest /></Table> : <Table node={node}>{children}</Table>;
    },
  };
}

/** `components` for the later parts: their items or rows alone. */
function restAlone(components: AnswerComponents): AnswerComponents {
  const { ul: List, ol: Numbered, table: Table, thead: Head } = components;
  return {
    ...components,
    ul: ({ children, node, ...props }: ListProps) => (isBlock(node) ? <>{children}</> : <List {...props}>{children}</List>),
    ol: ({ children, node, ...props }: ListProps) => (isBlock(node) ? <>{children}</> : <Numbered {...props}>{children}</Numbered>),
    table: function RestOfTable({ children, node }: TableProps) {
      const place = React.useContext(TablePlaceContext);
      useEffect(() => {
        if (place && isBlock(node)) place.nodes.current[place.index] = node;
      }, [place, node]);
      return isBlock(node) ? <>{children}</> : <Table node={node}>{children}</Table>;
    },
    thead: ({ children, node }: ListProps) => (isBlock(node) ? null : <Head>{children}</Head>),
  };
}

/**
 * One block of the answer. A list or table is drawn in parts: a new word parses and draws the last of them alone. Any
 * other block is one part, drawn the same way: a list that is none for a moment, its next line half written, keeps what
 * is drawn.
 */
const AnswerBlock = React.memo(function AnswerBlock({ source, components, citationMaps }: MarkdownBlockProps) {
  const parts = useMemo(() => partsOfBlock(source) ?? [source], [source]);
  const first = useMemo(() => withRest(components), [components]);
  const later = useMemo(() => restAlone(components), [components]);
  const nodes = useRef<(TableNode | undefined)[]>([]);
  const count = parts.length;
  const places = useMemo<TablePlace[]>(() => Array.from({ length: count }, (_, index) => ({ nodes, index })), [count]);
  // A table that got shorter (a correction) leaves no rows of the parts it no longer has.
  useEffect(() => {
    nodes.current.length = count;
  }, [count]);
  const draw = (part: string, i: number) => (
    <TablePlaceContext.Provider key={i} value={places[i]}>
      <MarkdownBlock
        source={part}
        components={i === 0 ? first : later}
        rest={i > 0}
        citationMaps={CITATION_MARKER.test(part) ? citationMaps : undefined}
      />
    </TablePlaceContext.Provider>
  );
  return <RestOfBlock.Provider value={parts.slice(1).map((part, i) => draw(part, i + 1))}>{draw(parts[0], 0)}</RestOfBlock.Provider>;
});

/** A citation marker (`[3]`): a block without one needn't redraw when only the citation data changes. */
const CITATION_MARKER = /\[\d+\]/;

/**
 * Where the typing caret goes: the last element of the answer holding prose (a paragraph, a heading, a list's last
 * item, the footnotes' last note, a closed `<details>` block's summary), or after a display formula, drawn after its
 * last line by CSS, so after any citation chip that ends it. None when the answer ends in code, a table, a quote or a
 * picture.
 */
function caretHost(box: HTMLElement): HTMLElement | null {
  let el = box.lastElementChild as HTMLElement | null;
  while (el) {
    if (el.tagName === 'UL' || el.tagName === 'OL' || el.tagName === 'SECTION') {
      el = el.lastElementChild as HTMLElement | null;
      continue;
    }
    // Closed, a details block shows only its summary: the caret follows that.
    if (el instanceof HTMLDetailsElement) {
      el = el.open ? (el.lastElementChild as HTMLElement | null) : el.querySelector<HTMLElement>(':scope > summary');
      continue;
    }
    if (el.tagName === 'SUMMARY') return el;
    // Display maths: the formula's own line, which the caret ends.
    if (el.classList.contains('katex-display')) return el.querySelector<HTMLElement>(':scope > .katex');
    let node = el.lastChild;
    while (node && node.nodeType === Node.TEXT_NODE && !node.textContent?.trim()) node = node.previousSibling;
    const last = node instanceof HTMLElement ? node : null;
    if (el.tagName === 'LI' && last && (last.matches('ul, ol') || last.classList.contains('rt-Text'))) {
      el = last;
      continue;
    }
    // A paragraph (`.rt-Text`) or a heading (`.rt-Heading` in the answer, `.rt-Text` in the narration).
    if (!el.matches('li, .rt-Text, .rt-Heading')) return null;
    // A picture closing the paragraph (`MarkdownImage`, a block-level box) stands alone: no caret under it.
    return last?.matches('.rt-Box') && last.querySelector('img') ? null : el;
  }
  return null;
}

export const AnswerContent = React.memo(function AnswerContent({
  content,
  citationMaps,
  citationCallbacks,
  isStreaming,
}: AnswerContentProps) {
  const citationMapsRef = useRef(citationMaps);
  citationMapsRef.current = citationMaps;
  const citationCallbacksRef = useRef(citationCallbacks);
  citationCallbacksRef.current = citationCallbacks;

  // eslint-disable-next-line react-hooks/exhaustive-deps
  const components = useMemo(
    () => withAnswerProse(createMarkdownComponents(citationMapsRef, citationCallbacksRef)),
  []);
  const openingComponents = useMemo(() => withOpeningHeading(components), [components]);

  // While it streams the text is revealed a little every frame (`useFramePacedText`), not in the bursts it arrives in.
  const paced = useFramePacedText(content, Boolean(isStreaming));
  // A footnote reference shows with its definition: what is drawn may stop between the two.
  const drawn = isStreaming || paced !== content ? withoutUndefinedFootnotes(paced) : paced;
  // Pipeline order matters:
  // 1. preprocessHtmlCodeBlocks  — convert <pre><code> to fenced blocks
  // 2. preprocessHtmlIndentation — strip ≥4-space indent from HTML tag lines
  //    so remark treats them as HTML blocks, not indented code blocks
  // 3. preprocessMath            — \[..\] / \(..\) → $$..$$  (both forms)
  //    (skips fenced blocks created by step 1)
  const normalizedContent = useMemo(
    () => preprocessMath(preprocessHtmlIndentation(preprocessHtmlCodeBlocks(chatExtension.answer.toMarkdown(drawn)))),
    [drawn],
  );

  // Split while streaming, so settled blocks skip re-parsing on every flush (see `MarkdownBlock`), and the same way
  // once done, so the saved answer that replaces the streamed one keeps every block in place.
  const blocks = useMemo(
    // Leading blank lines render nothing: dropped, the first block starts on the answer's first line.
    () => splitMarkdownBlocks(normalizedContent.replace(/^(?:[ \t]*\n)+/, '')),
    [normalizedContent],
  );

  // The caret is a pseudo-element of the element `caretHost` picks, so drawing it never splits the text.
  const boxRef = useRef<HTMLDivElement>(null);
  useStreamFade(boxRef, Boolean(isStreaming));
  useLayoutEffect(() => {
    const box = boxRef.current;
    if (!box) return;
    const host = isStreaming ? caretHost(box) : null;
    const current = box.querySelector('[data-caret]');
    if (current === host) return;
    current?.removeAttribute('data-caret');
    host?.setAttribute('data-caret', '');
  });

  return (
    <Box ref={boxRef} className="answer-prose">
      <WritingContext.Provider value={Boolean(isStreaming)}>
        {blocks.map((block, i) => (
          <AnswerBlock
            key={i}
            source={block}
            components={i === 0 ? openingComponents : components}
            citationMaps={CITATION_MARKER.test(block) ? citationMaps : undefined}
          />
        ))}
      </WritingContext.Provider>
    </Box>
  );
});
