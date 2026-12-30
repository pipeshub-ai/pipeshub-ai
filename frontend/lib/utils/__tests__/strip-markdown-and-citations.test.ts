import { describe, expect, it } from 'vitest';
import { stripMarkdownAndCitations } from '../markdown-text';

describe('stripMarkdownAndCitations', () => {
  it('takes out citations, headings, emphasis, backticks and link targets, as before', () => {
    expect(
      stripMarkdownAndCitations('## Plan\n\nThe **budget** is *final* [1][2], see [the wiki](https://example.com) and `npm ci`.\n\n---\n\n\n\nDone [3].'),
    ).toBe('Plan\n\nThe budget is final, see the wiki and npm ci.\n\nDone.');
  });

  it('leaves the numbers in code alone, in a span, a block and a block written on one line', () => {
    expect(stripMarkdownAndCitations('run `items[0] = rows[12]` please [1]')).toBe('run items[0] = rows[12] please');
    expect(stripMarkdownAndCitations('Like this [1]:\n\n```js\nconst x = items[0];\nconst y = m[1][2];\n```\n\nThat is all [2].')).toBe(
      'Like this:\n\nconst x = items[0];\nconst y = m[1][2];\n\nThat is all.',
    );
    expect(stripMarkdownAndCitations('run ```js const x = items[0]; ``` please')).toBe('run js const x = items[0];  please');
  });

  it('gives a block its own lines: no fences, stars, hashes and blank lines kept, the indent of its list item gone', () => {
    const code = '# setup\n\n\n\ndef power(a, **kw):\n    return a ** 2 * kw["n"][1]';
    expect(stripMarkdownAndCitations(`Try:\n\n\`\`\`python\n${code}\n\`\`\``)).toBe(`Try:\n\n${code}`);
    expect(stripMarkdownAndCitations('1. First:\n   ```bash\n   cd app\n     npm ci\n   ```\n2. Then rest')).toBe(
      '1. First:\ncd app\n  npm ci\n2. Then rest',
    );
    expect(stripMarkdownAndCitations('~~~\na[1]\n~~~')).toBe('a[1]');
    expect(stripMarkdownAndCitations('````md\n```js\na[1]\n```\n````')).toBe('```js\na[1]\n```');
    // An answer that was cut off inside its code.
    expect(stripMarkdownAndCitations('Try:\n```js\nconst a = rows[1]')).toBe('Try:\nconst a = rows[1]');
  });

  it('takes for code only what the page does: a fence starts its line, and the same one alone on a line ends it', () => {
    expect(stripMarkdownAndCitations('Great~~~ the **plan** is ready [1]. See [the wiki](https://example.com) [2].')).toBe(
      'Great~~~ the plan is ready. See the wiki.',
    );
    expect(stripMarkdownAndCitations("```js\nconst s = '```';\nconst a = rows[1];\n```\n\nThat is **all** [2].")).toBe(
      "const s = '```';\nconst a = rows[1];\n\nThat is all.",
    );
    expect(stripMarkdownAndCitations('> ```js\n> a[1];\n> ```\n\nThat is **all** [2].')).toBe('a[1];\n\nThat is all.');
    expect(stripMarkdownAndCitations('Three ticks alone ``` say **nothing** [1].')).toBe('Three ticks alone ``` say nothing.');
  });

  it('ends code in a quote with the quote, whether its fence closes or not', () => {
    expect(stripMarkdownAndCitations('> ~~~js\n> x[1]\n\nOutside **bold** [1].')).toBe('x[1]\n\nOutside bold.');
    expect(stripMarkdownAndCitations('> ```\n> x[1]\n> ```\n> Said **so** [1].')).toBe('x[1]\n> Said so.');
  });

  it('ends a block only with its own sign: a line of both is code', () => {
    expect(stripMarkdownAndCitations('~~~\n~~~```')).toBe('~~~```');
    expect(stripMarkdownAndCitations('```\na[1]\n```~~~\nb[2]\n`````\nThen [3].')).toBe('a[1]\n```~~~\nb[2]\nThen.');
  });

  it('ends a block only where it stands: a quoted fence in it is code', () => {
    expect(stripMarkdownAndCitations('```md\n> ```\n```\n**Done** [1].')).toBe('> ```\nDone.');
  });

  it('finds a block that starts right after its list marker', () => {
    expect(stripMarkdownAndCitations('1. ```bash\n   cd app[1]\n   npm ci\n   ```\n2. Then **rest** [1]')).toBe(
      '1. cd app[1]\nnpm ci\n2. Then rest',
    );
  });

  it('keeps the spaces of a span, but for the one on each side that only sets it off', () => {
    expect(stripMarkdownAndCitations('Indent by `  two`, split at `  |  ` or ` ` [1].')).toBe('Indent by   two, split at  |  or  .');
  });

  it('reads a span between as many backticks as it opens with, over a line end too', () => {
    expect(stripMarkdownAndCitations('Type ``a`b[1]`` or `` `x[2]` `` [3].')).toBe('Type a`b[1] or `x[2]`.');
    // Two alone in their paragraphs are no pair.
    expect(stripMarkdownAndCitations('Run `npm\nci x[1]` [2].\n\nA stray ` is **no** span [3].\n\nNor ` here.')).toBe(
      'Run npm ci x[1].\n\nA stray ` is no span.\n\nNor ` here.',
    );
  });

  it('stays quick with a very long answer', () => {
    const long = Array.from({ length: 1000 }, (_, i) => `Line ${i} has \`code[${i}]\`, a stray \` and ~~~ [${i}].`).join('\n');
    const started = performance.now();
    expect(stripMarkdownAndCitations(`${long}\n\`\`\`js\n${'x[1] = 2;\n'.repeat(5_000)}`).startsWith('Line 0 has code[0]')).toBe(true);
    // It takes a fifth of a second: the rest is for a busy machine.
    expect(performance.now() - started).toBeLessThan(3000);
  });

  it('takes the stars off words, not out of a sum', () => {
    expect(stripMarkdownAndCitations('2 * 3 * 4 is **24**, ***really***, and **run `a[0] * b` *now***')).toBe(
      '2 * 3 * 4 is 24, really, and run a[0] * b now',
    );
  });

  it('keeps a number the caller says is no citation', () => {
    expect(stripMarkdownAndCitations('Sales [2024] rose [1].', (n) => n === 1)).toBe('Sales [2024] rose.');
  });

  it('takes out the link a stored answer gives a citation with it', () => {
    expect(stripMarkdownAndCitations('It is Maple [1](https://host/record/r-1/preview#blockIndex=3) today [[2]](/record/r-2).')).toBe(
      'It is Maple today.',
    );
  });
});
