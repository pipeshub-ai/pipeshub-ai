'use client';

import React, { useEffect, useMemo, useRef, useState } from 'react';
import { createElement as createCodeElement } from 'react-syntax-highlighter';
import { codeLines, type CodeLine, type CodeLines } from '../../utils/code-lines';

export type CodeTheme = Record<string, React.CSSProperties>;

/** Lines drawn as one block: a new word draws and lays out its own block again, none of the others. */
const GROUP_LINES = 20;

/** Once code that was coloured piece by piece has not grown for this long, all of it is coloured once more in one go. */
const STILL_MS = 1000;

type PieceProps = { className?: string; style?: React.CSSProperties };
const knownPieces = new WeakMap<CodeTheme, Map<string, PieceProps>>();

/** What the theme gives a piece with these token classes. The highlighter searches the whole theme for it: once is enough. */
function pieceProps(theme: CodeTheme, classes: readonly string[]): PieceProps {
  let known = knownPieces.get(theme);
  if (!known) knownPieces.set(theme, (known = new Map()));
  const id = classes.join('.');
  let props = known.get(id);
  if (!props) {
    const drawn = createCodeElement({
      node: { type: 'element', tagName: 'span', properties: { className: [...classes] }, children: [] },
      stylesheet: theme,
      useInlineStyles: true,
      key: id,
    } as unknown as Parameters<typeof createCodeElement>[0]) as React.ReactElement<PieceProps>;
    props = { className: drawn.props.className, style: drawn.props.style };
    known.set(id, props);
  }
  return props;
}

const CodeGroup = React.memo(
  function CodeGroup({ lines, theme, last }: { lines: readonly CodeLine[]; theme: CodeTheme; last: boolean }) {
    return (
      <span style={{ display: 'block' }}>
        {lines.map((line, i) => (
          <React.Fragment key={i}>
            {line.pieces.map((piece, j) =>
              piece.classes.length > 0 ? (
                <span key={j} {...pieceProps(theme, piece.classes)}>
                  {piece.text}
                </span>
              ) : (
                piece.text
              ),
            )}
            {last && i === lines.length - 1 ? null : '\n'}
          </React.Fragment>
        ))}
      </span>
    );
  },
  (a, b) =>
    a.theme === b.theme && a.last === b.last && a.lines.length === b.lines.length && a.lines.every((line, i) => line === b.lines[i]),
);

/** The coloured text of a code block. While it is written, a word costs the same after 800 lines as after 60. */
export function CodeText({ text, language, theme }: { text: string; language: string; theme: CodeTheme }) {
  const drawn = useRef<CodeLines | null>(null);
  const [still, setStill] = useState<string | null>(null);
  // eslint-disable-next-line react-hooks/refs -- intentional: what was coloured last only saves colouring it again
  const code = useMemo(() => codeLines(drawn.current, text, language, still === text), [text, language, still]);
  useEffect(() => {
    drawn.current = code;
    if (code.whole) return undefined;
    const timer = setTimeout(() => setStill(text), STILL_MS);
    return () => clearTimeout(timer);
  }, [code, text]);

  const groups: React.ReactNode[] = [];
  for (let at = 0; at < code.lines.length; at += GROUP_LINES) {
    groups.push(
      <CodeGroup key={at} lines={code.lines.slice(at, at + GROUP_LINES)} theme={theme} last={at + GROUP_LINES >= code.lines.length} />,
    );
  }
  return <>{groups}</>;
}
