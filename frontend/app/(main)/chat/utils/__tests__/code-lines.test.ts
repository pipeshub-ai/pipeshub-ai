import { beforeEach, describe, expect, it, vi } from 'vitest';

const colouring = vi.hoisted(() => ({ longest: 0 }));
vi.mock('refractor/all', async (original) => {
  const real = await original<typeof import('refractor/all')>();
  const refractor = Object.create(real.refractor);
  refractor.highlight = (text: string, language: string) => {
    colouring.longest = Math.max(colouring.longest, text.split('\n').length);
    return real.refractor.highlight(text, language);
  };
  return { ...real, refractor };
});

import { codeLines, UNSETTLED_LINES, type CodeLines } from '../code-lines';

const PYTHON = Array.from({ length: 120 }, (_, i) =>
  i % 9 === 4
    ? `"""Step ${i}\nof the plan,\nin three lines."""`
    : i % 9 === 7
      ? `# note ${i}\n`
      : `def step_${i}(done: int, total=${i}):  # one two\n    return f"{done / total:.0%} of {total}"`,
).join('\n');
const TSX = Array.from({ length: 32 }, (_, i) => `/* Part ${i}\n   of the page */\nexport const Part${i} = ({ rows }: Props) => {\n  return <Row key={\`row-\${${i}}\`} label="Part ${i}">{rows.length > ${i} && 'many'}</Row>;\n};\n`).join('');

const textOf = (code: CodeLines) => code.lines.map((line) => line.pieces.map((piece) => piece.text).join('')).join('\n');
const keys = (code: CodeLines) => code.lines.map((line) => line.key);
/** The code as it is written, a word at a time; `each` sees every step. */
function written(text: string, language: string, each: (code: CodeLines, text: string) => void = () => {}): CodeLines {
  let code: CodeLines | null = null;
  let so = '';
  for (const word of text.match(/\s*\S+|\s+$/g)!) {
    so += word;
    code = codeLines(code, so, language);
    each(code, so);
  }
  return code!;
}

beforeEach(() => {
  colouring.longest = 0;
});

describe('codeLines', () => {
  it.each([['python', PYTHON], ['tsx', TSX]])('%s: holds all the text at every word, and ends with the colours it has as a whole', (language, text) => {
    const end = written(text, language, (code, so) => expect(textOf(code) === so).toBe(true));
    expect(keys(end)).toEqual(keys(codeLines(null, text, language)));
  });

  it('colours the last lines alone again, however long the code gets', () => {
    written(PYTHON, 'python');
    expect(PYTHON.split('\n').length).toBeGreaterThan(200);
    // What is unsettled, and the few lines a token across the break can add.
    expect(colouring.longest).toBeLessThanOrEqual(UNSETTLED_LINES * 2 + 5);
  });

  it('keeps the lines that came out the same, so they are not drawn again', () => {
    const half = written(PYTHON.slice(0, 4000), 'python');
    const more = codeLines(half, `${PYTHON.slice(0, 4000)} more words`, 'python');
    expect(more.lines.slice(0, -1).every((line, i) => line === half.lines[i])).toBe(true);
    expect(more.lines.at(-1)).not.toBe(half.lines.at(-1));
  });

  it('does not end a part inside a comment or a string of many lines', () => {
    const text = `const a = 1;\n/* ${Array.from({ length: UNSETTLED_LINES * 3 }, (_, i) => `line ${i}`).join('\n')}\n*/\nconst b = 2;`;
    const end = written(text, 'javascript');
    expect(keys(end)).toEqual(keys(codeLines(null, text, 'javascript')));
  });

  it('puts right with `whole` what only the end of a long token shows', () => {
    // Without its closing quotes a docstring reads as code, and by then its first lines have settled.
    const text = `def f():\n    """${Array.from({ length: UNSETTLED_LINES * 3 }, (_, i) => `return ${i} if done`).join('\n')}\n    """\n    return 1`;
    const grown = written(text, 'python');
    expect(grown.whole).toBe(false);
    const whole = codeLines(grown, text, 'python', true);
    expect(whole.whole).toBe(true);
    expect(keys(whole)).toEqual(keys(codeLines(null, text, 'python')));
    // The lines that were right stay as they are.
    expect(whole.lines[0]).toBe(grown.lines[0]);
  });

  it('follows a correction of the last lines, and starts anew when the code is another', () => {
    const grown = written(PYTHON, 'python');
    const corrected = codeLines(grown, `${PYTHON.slice(0, -20)}other end`, 'python');
    expect(textOf(corrected)).toBe(`${PYTHON.slice(0, -20)}other end`);
    expect(corrected.lines[0]).toBe(grown.lines[0]);
    expect(textOf(codeLines(grown, 'a = 1\nb = 2', 'python'))).toBe('a = 1\nb = 2');
    expect(keys(codeLines(grown, PYTHON, 'ruby'))).toEqual(keys(codeLines(null, PYTHON, 'ruby')));
  });

  it('gives plain lines for a language nobody knows, and for none', () => {
    for (const language of ['no-such-language', '', 'text']) {
      expect(codeLines(null, 'one\n\ntwo', language).lines.map((line) => line.pieces)).toEqual([[{ classes: [], text: 'one' }], [], [{ classes: [], text: 'two' }]]);
    }
  });
});
