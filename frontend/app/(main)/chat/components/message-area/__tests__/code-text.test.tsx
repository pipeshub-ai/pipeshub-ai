import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render } from '@testing-library/react';
import { Prism } from 'react-syntax-highlighter';
import { oneDark, oneLight } from 'react-syntax-highlighter/dist/esm/styles/prism';
import { CodeText, type CodeTheme } from '../code-text';

const LIGHT = oneLight as CodeTheme;
const DARK = oneDark as CodeTheme;

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const SAMPLES: Record<string, string> = {
  python: '@cached\ndef progress(done: int, total: int) -> str:\n    """How much\n    is done."""\n    return f"{done / total:.0%} of the plan"  # a note\n',
  tsx: 'export function Panel({ rows }: Props) {\n  /* one\n     two */\n  return <Row key="a" {...rest} on={() => pick(`id-${r.id}`)} />;\n}\n',
  html: '<!doctype html>\n<style>\n  .a > b { color: red; }\n</style>\n<script>\n  const a = "b" + 1;\n</script>\n<p class="x">Hi &amp; bye</p>\n',
  bash: 'for f in *.txt; do\n  echo "$f" | tr a-z A-Z # shout\ndone\n',
  sql: "select id, count(*) from users where name like 'a%' group by id;\n",
  json: '{\n  "name": "a",\n  "list": [1, true, null]\n}\n',
  diff: '--- a\n+++ b\n@@ -1 +1 @@\n-old\n+new\n',
  nosuchlanguage: 'plain <words> here\n\n  and there\n',
};

/** Every letter with the colours it is drawn in, its own element's and those around it. */
function letters(root: Element): string[] {
  const out: string[] = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const styles: string[] = [];
    for (let el = node.parentElement; el && el !== root; el = el.parentElement) {
      const style = el.getAttribute('style');
      if (style && style !== 'display: block;') styles.push(style);
    }
    for (const letter of (node as Text).data) out.push(letter === '\n' ? letter : `${letter} ${styles.join(' | ')}`);
  }
  return out;
}

describe('CodeText', () => {
  it.each(Object.keys(SAMPLES).flatMap((language) => [[language, 'light', LIGHT], [language, 'dark', DARK]] as const))(
    '%s, %s: every letter has the colour the highlighter gives it',
    (language, _name, theme) => {
      const ours = render(<code><CodeText text={SAMPLES[language]} language={language} theme={theme} /></code>);
      const library = render(<Prism language={language} style={theme} PreTag="div">{SAMPLES[language]}</Prism>);
      expect(letters(ours.container.querySelector('code')!)).toEqual(letters(library.container.querySelector('code')!));
    },
  );

  it('keeps what is drawn while more is written', () => {
    const text = Array.from({ length: 90 }, (_, i) => `const a${i} = ${i};`).join('\n');
    const view = (words: string) => <code><CodeText text={words} language="js" theme={LIGHT} /></code>;
    const { container, rerender } = render(view(text.slice(0, 900)));
    const first = container.querySelector('code')!.firstElementChild!;
    const inside = [...first.childNodes];
    for (let end = 940; end <= text.length + 40; end += 40) rerender(view(text.slice(0, end)));
    expect(container.textContent).toBe(text);
    expect(container.querySelector('code')!.firstElementChild).toBe(first);
    inside.forEach((node, i) => expect(first.childNodes[i]).toBe(node));
  });

  it('colours long code once more as a whole when no more comes', () => {
    vi.useFakeTimers();
    // The end of a long docstring shows that its first lines, drawn as code by then, are text.
    const text = `def f():\n    """${Array.from({ length: 100 }, (_, i) => `return ${i}`).join('\n')}\n    """\n`;
    const view = (words: string) => <code><CodeText text={words} language="python" theme={LIGHT} /></code>;
    const { container, rerender } = render(view(''));
    for (let end = 60; end < text.length + 60; end += 60) rerender(view(text.slice(0, end)));
    const whole = render(<code><CodeText text={text} language="python" theme={LIGHT} /></code>);
    const right = letters(whole.container.querySelector('code')!);
    expect(letters(container.querySelector('code')!)).not.toEqual(right);
    act(() => vi.advanceTimersByTime(1000));
    expect(letters(container.querySelector('code')!)).toEqual(right);
  });
});
