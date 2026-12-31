import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import ReactMarkdown from 'react-markdown';
import rehypeKatex from 'rehype-katex';
import remarkMath from 'remark-math';
import katex from 'katex';
import type { Pluggable } from 'unified';
import { rehypeFormulas } from '../rehype-formulas';

afterEach(() => {
  vi.restoreAllMocks();
});

const drawn = (plugin: Pluggable, text: string) =>
  renderToStaticMarkup(
    <ReactMarkdown remarkPlugins={[[remarkMath, { singleDollarTextMath: false }]]} rehypePlugins={[plugin]}>
      {text}
    </ReactMarkdown>,
  );

const SAMPLES: Record<string, string> = {
  'in a sentence': 'The energy $$E = mc^2$$ of a body, and again $$E = mc^2$$, then $$\\sqrt{x}$$.',
  'on its own': 'Before\n\n$$\n\\frac{a}{b} + \\sum_{i=1}^n i\n$$\n\nafter',
  'the same one in a sentence and on its own': 'First $$x_1$$.\n\n$$\nx_1\n$$',
  'in a list, and in bold': '- **one $$a^2$$**\n- two $$b_{2}$$\n  - three $$a^2$$',
  'in a code block for maths, and code that is none': '```math\n\\int_0^1 x\\,dx\n```\n\n```js\nconst a = 1;\n```\n\n`$$x$$`',
  'one that is broken': 'A slip: $$\\frac{a$$ and $$\\nosuchthing x$$ here',
};

describe('formulas', () => {
  it.each(Object.entries(SAMPLES))('%s: look as KaTeX draws them, the first time and after', (_name, text) => {
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    const right = drawn(rehypeKatex, text);
    expect(drawn(rehypeFormulas, text)).toBe(right);
    expect(drawn(rehypeFormulas, text)).toBe(right);
  });

  it('are drawn once, however many words come in after them', () => {
    const draws = vi.spyOn(katex, 'renderToString');
    const words = 'is what a body at rest holds and that is a lot'.split(' ');
    words.forEach((_, i) => drawn(rehypeFormulas, `Here $$E_7 = m c^2$$ ${words.slice(0, i + 1).join(' ')}`));
    expect(draws).toHaveBeenCalledTimes(1);
  });
});
