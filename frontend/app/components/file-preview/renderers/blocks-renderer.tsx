'use client';

import { memo, useMemo, type ReactNode } from 'react';
import ReactMarkdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeRaw from 'rehype-raw';
import rehypeSanitize from 'rehype-sanitize';
import { rehypeSafeInlineStyle } from '@/lib/markdown/untrusted-html';
import { SafeMarkdownImage } from '@/app/components/ui/safe-markdown-image';
import { markdownUrlTransform } from '@/lib/utils/image-url-policy';
import { MARKDOWN_COMPONENTS, MARKDOWN_PREVIEW_SANITIZE_SCHEMA, MarkdownRenderer, type MarkdownRendererProps } from './markdown-renderer';

/** What the viewer reads of a stored `application/blocks` record. Everything else in it is ignored. */
interface Block {
  type?: string;
  sub_type?: string | null;
  format?: string | null;
  parent_index?: number | null;
  data?: unknown;
  table_row_metadata?: { is_header?: boolean } | null;
}

interface BlockGroup {
  type?: string;
  name?: string | null;
  parent_index?: number | null;
  format?: string | null;
  data?: unknown;
  table_metadata?: { column_names?: string[] | null } | null;
}

export type Piece =
  | { kind: 'block'; block: Block }
  | { kind: 'title'; text: string }
  | { kind: 'table'; header: string[] | null; rows: string[][] };

const text = (value: unknown): string => (typeof value === 'string' ? value : '');

function cellsOf(block: Block): string[] {
  const data = (block.data ?? {}) as { cells?: unknown; row_natural_language_text?: unknown };
  return Array.isArray(data.cells) ? data.cells.map((c) => String(c ?? '')) : [text(data.row_natural_language_text)];
}

/** The record in reading order: a group's own text before its first block, and rows of one table together. */
export function piecesOf(json: string): Piece[] {
  const parsed = JSON.parse(json) as { blocks?: Block[] | null; block_groups?: BlockGroup[] | null } | null;
  const blocks = Array.isArray(parsed?.blocks) ? parsed.blocks : [];
  const groups = Array.isArray(parsed?.block_groups) ? parsed.block_groups : [];
  const pieces: Piece[] = [];
  const shown = new Set<number>();
  const open = (index: number | null | undefined) => {
    const chain: number[] = [];
    for (let i = index; typeof i === 'number' && groups[i] && !shown.has(i); i = groups[i].parent_index) {
      shown.add(i);
      chain.unshift(i);
    }
    for (const i of chain) {
      const { name, data, type, format } = groups[i];
      if (name) pieces.push({ kind: 'title', text: name });
      const isTable = type === 'table';
      const body = isTable ? text((data as { table_summary?: unknown } | null)?.table_summary) : text(data);
      if (body) pieces.push({ kind: 'block', block: { type: 'text', format: (!isTable && format) || 'markdown', data: body } });
    }
  };
  // Groups are listed in reading order. One with no block below it is never opened by a block, so it is opened here,
  // before the first group that comes after it.
  const reached = new Set<number>();
  for (const { parent_index } of blocks) {
    for (let i = parent_index; typeof i === 'number' && groups[i] && !reached.has(i); i = groups[i].parent_index) reached.add(i);
  }
  let passed = 0;
  const openThrough = (index: number | null | undefined) => {
    for (; typeof index === 'number' && passed < index && passed < groups.length; passed++) if (!reached.has(passed)) open(passed);
    open(index);
  };
  let table: { parent: number | null | undefined; piece: Extract<Piece, { kind: 'table' }> } | null = null;
  for (const block of blocks) {
    openThrough(block.parent_index);
    if (block.type !== 'table_row') {
      table = null;
      pieces.push({ kind: 'block', block });
      continue;
    }
    if (!table || table.parent !== block.parent_index) {
      const names = typeof block.parent_index === 'number' ? groups[block.parent_index]?.table_metadata?.column_names : null;
      table = { parent: block.parent_index, piece: { kind: 'table', header: names?.length ? names : null, rows: [] } };
      pieces.push(table.piece);
    }
    if (!block.table_row_metadata?.is_header) table.piece.rows.push(cellsOf(block));
    else table.piece.header ??= cellsOf(block);
  }
  groups.forEach((_, i) => open(i));
  return pieces;
}

const INLINE_CODE = { backgroundColor: 'var(--slate-3)', padding: '1px 5px', borderRadius: 'var(--radius-1)', fontFamily: 'monospace', fontSize: '0.9em', overflowWrap: 'anywhere' } as const;
const CODE_BOX = { maxWidth: '100%', maxHeight: '420px', backgroundColor: 'var(--slate-3)', padding: 'var(--space-3)', borderRadius: 'var(--radius-2)', overflow: 'auto', margin: '0 0 var(--space-3)', fontFamily: 'monospace', fontSize: '13px', lineHeight: 1.5, color: 'var(--slate-12)' } as const;

const BLOCK_COMPONENTS: Components = {
  ...MARKDOWN_COMPONENTS,
  // Prompts and facts are typed line by line, so a line end is kept, as in a comment on GitHub.
  p: ({ node: _node, ...props }) => (
    <p style={{ maxWidth: '736px', margin: '0 0 var(--space-3)', lineHeight: 1.6, color: 'var(--slate-12)', whiteSpace: 'pre-line', overflowWrap: 'anywhere' }} {...props} />
  ),
  code: ({ node: _node, ...props }) => <code style={INLINE_CODE} {...props} />,
  pre: ({ node: _node, ...props }) => <pre style={CODE_BOX} {...props} className="keep-scrollbar" />,
};

/** Tags in Markdown are shown as written: these are records of text, where `<Foo>` is something a person said. */
function Markdown({ children }: { children: string }) {
  return (
    <ReactMarkdown remarkPlugins={[remarkGfm]} urlTransform={markdownUrlTransform} components={BLOCK_COMPONENTS}>
      {children}
    </ReactMarkdown>
  );
}

/** Text as it is, with its line ends: nothing in it is markup. */
function Plain({ children }: { children: string }) {
  return <p style={{ maxWidth: '736px', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{children}</p>;
}

function Html({ children }: { children: string }) {
  return (
    <ReactMarkdown
      rehypePlugins={[rehypeRaw, [rehypeSanitize, MARKDOWN_PREVIEW_SANITIZE_SCHEMA], rehypeSafeInlineStyle]}
      urlTransform={markdownUrlTransform}
      components={BLOCK_COMPONENTS}
    >
      {children}
    </ReactMarkdown>
  );
}

/** Who speaks, as the coding-session records write it at the start of a block. */
const SPEAKER = /^(User|Task|Claude): /;

function TextBlockView({ block }: { block: Block }): ReactNode {
  const data = text(block.data);
  if (block.sub_type === 'divider') return <hr />;
  if (!data.trim()) return null;
  if (block.sub_type === 'code' || block.sub_type === 'equation' || block.format === 'code' || block.format === 'json') {
    return <pre style={CODE_BOX} className="keep-scrollbar"><code>{data}</code></pre>;
  }
  const plain = block.format === 'txt';
  if (block.format === 'html') return <Html>{data}</Html>;
  if (block.sub_type === 'heading') return <h2 style={{ maxWidth: '736px', margin: '0 0 var(--space-3)', fontSize: '24px', fontWeight: 600, color: 'var(--slate-12)' }}>{plain ? data : data.replace(/^#+\s+/, '')}</h2>;
  if (block.sub_type === 'quote') return <blockquote style={{ borderLeft: '4px solid var(--slate-6)', paddingLeft: 'var(--space-3)', margin: 0 }}>{plain ? <Plain>{data}</Plain> : <Markdown>{data}</Markdown>}</blockquote>;
  if (block.sub_type === 'list_item' && plain) return <ul><li><Plain>{data}</Plain></li></ul>;
  if (plain) return <Plain>{data}</Plain>;
  if (block.sub_type === 'list_item') return <Markdown>{/^\s*([-*+]|\d+[.)])\s/.test(data) ? data : `- ${data}`}</Markdown>;

  const speaker = SPEAKER.exec(data);
  if (!speaker) return <Markdown>{data}</Markdown>;
  const asked = speaker[1] !== 'Claude';
  return (
    <div
      style={asked
        ? { maxWidth: '736px', boxSizing: 'border-box', margin: 'var(--space-5) 0 var(--space-3)', padding: 'var(--space-3) var(--space-3) 1px', borderRadius: 'var(--radius-3)', backgroundColor: 'var(--accent-3)' }
        : undefined}
    >
      <div style={{ marginBottom: 'var(--space-1)', fontSize: '13px', fontWeight: 600, color: asked ? 'var(--accent-11)' : 'var(--slate-11)' }}>{speaker[0]}</div>
      <Markdown>{data.slice(speaker[0].length)}</Markdown>
    </div>
  );
}

function PieceView({ piece }: { piece: Piece }): ReactNode {
  if (piece.kind === 'title') return <h3 style={{ fontSize: '20px', fontWeight: 600, color: 'var(--slate-12)' }}>{piece.text}</h3>;
  if (piece.kind === 'table') {
    const border = { border: '1px solid var(--slate-6)', padding: 'var(--space-2)', textAlign: 'left' } as const;
    return (
      <div className="keep-scrollbar" style={{ overflowX: 'auto', marginBottom: 'var(--space-3)' }}>
        <table style={{ borderCollapse: 'collapse' }}>
          {piece.header && <thead><tr>{piece.header.map((c, i) => <th key={i} style={border}>{c}</th>)}</tr></thead>}
          <tbody>{piece.rows.map((row, r) => <tr key={r}>{row.map((c, i) => <td key={i} style={border}>{c}</td>)}</tr>)}</tbody>
        </table>
      </div>
    );
  }
  const { block } = piece;
  if (block.type === 'image') {
    const uri = text((block.data as { uri?: unknown } | null)?.uri);
    return uri ? <SafeMarkdownImage src={uri} alt="" style={{ maxWidth: '100%', height: 'auto' }} /> : null;
  }
  return <TextBlockView block={block} />;
}

/** One Markdown document per block, so an unclosed fence or comment in one cannot take in the ones after it. */
const BlocksPage = memo(function BlocksPage({ content }: { content: string }) {
  return <>{piecesOf(content).map((piece, i) => <PieceView key={i} piece={piece} />)}</>;
});

/** `_a_` and `__a__` without their marks. One pass, so names full of underscores cost no more than other text. */
function withoutUnderscores(value: string): string {
  const runs = [...value.matchAll(/_+/g)].map(({ 0: { length }, index }) => ({ start: index, end: index + length, length }));
  const marks = new Set<number>();
  let opened = -1;
  runs.forEach(({ start, end, length }, i) => {
    const before = value[start - 1] ?? ' ';
    const after = value[end] ?? ' ';
    if (opened >= 0 && runs[opened].length === length && /\S/.test(before) && !/\w/.test(after)) {
      marks.add(opened).add(i);
      opened = -1;
    } else if (length <= 2 && !/\w/.test(before) && /\S/.test(after)) opened = i;
  });
  let at = 0;
  let out = '';
  for (const i of marks) {
    out += value.slice(at, runs[i].start);
    at = runs[i].end;
  }
  return out + value.slice(at);
}

/** A quote as the page shows it: the index keeps the Markdown marks, which are not in the rendered text. */
export function withoutMarks(quote: string): string {
  return quote
    .replace(SPEAKER, '')
    .replace(/^[ \t]*(?:(?:[-*+>]|\*\*|\d{1,9}[.)]|#{1,6})[ \t]+)+/gm, '')
    .split(/(`[^`]*`)/) // what is in a code span is shown as it is
    .map((part, i) => (i % 2 ? part.slice(1, -1) : withoutUnderscores(part
      .replace(/\[([^\][]*)\]\([^()\s]*\)/g, '$1')
      .replace(/\*\*|~~|`/g, '')
      .replace(/(^|[^\w*])\*(?=\S)([^*\n]*[^*\s])\*(?![\w*])/g, '$1$2'))))
    .join('');
}

/** Shows an `application/blocks` record: loading, errors and citation highlights are the Markdown viewer's. */
export function BlocksRenderer(props: Omit<MarkdownRendererProps, 'Page'>) {
  const { citations } = props;
  // As stored first, which is how a command is shown, then as rendered.
  const quotes = useMemo(
    () => citations?.map((c) => ({ ...c, altContent: withoutMarks(c.content) })),
    [citations],
  );
  return <MarkdownRenderer {...props} citations={quotes} Page={BlocksPage} />;
}
