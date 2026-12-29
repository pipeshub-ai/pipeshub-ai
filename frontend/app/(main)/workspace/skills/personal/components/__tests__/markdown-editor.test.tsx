import React from 'react';
import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, cleanup, waitFor, act, fireEvent } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import type { Editor } from '@tiptap/core';
import { MarkdownEditor } from '../markdown-editor';

afterEach(() => cleanup());

// jsdom has no layout, and ProseMirror measures the selection range when a
// toolbar command scrolls it into view.
if (!Range.prototype.getClientRects) {
  Range.prototype.getClientRects = () => [] as unknown as DOMRectList;
  Range.prototype.getBoundingClientRect = () => new DOMRect();
}

const h = React.createElement;

// Covers every construct the toolbar can produce plus a document that ends in
// a fenced block, which is where trailing-paragraph handling would show up.
const SKILL_BODY = [
  '# Title',
  '',
  '## Section',
  '',
  'Plain text with **bold**, *italic*, `code` and a [link](https://example.com/a).',
  '',
  '- one',
  '- two',
  '',
  '1. first',
  '2. second',
  '',
  '> quoted',
  '',
  '---',
  '',
  '```python',
  'print("hi")',
  '```',
].join('\n');

function renderEditor(value: string, onChange = vi.fn()) {
  const utils = render(h(Theme, null, h(MarkdownEditor, { value, onChange })));
  return { ...utils, onChange };
}

// Tiptap attaches the instance to its root element; the component does not
// expose it any other way.
async function getEditor(container: HTMLElement): Promise<Editor> {
  let editor: Editor | undefined;
  await waitFor(() => {
    const dom = container.querySelector('.ProseMirror') as (HTMLElement & { editor?: Editor }) | null;
    editor = dom?.editor;
    expect(editor).toBeDefined();
  });
  return editor as Editor;
}

function markdownOf(editor: Editor): string {
  return (editor.storage as unknown as { markdown: { getMarkdown: () => string } }).markdown.getMarkdown();
}

function toolbarButton(container: HTMLElement, icon: string): HTMLButtonElement {
  const button = Array.from(container.querySelectorAll('button')).find((b) => b.textContent === icon);
  if (!button) throw new Error(`no toolbar button for ${icon}`);
  return button;
}

describe('MarkdownEditor', () => {
  it('round-trips a SKILL.md body byte for byte', async () => {
    const { container, onChange } = renderEditor(SKILL_BODY);
    const editor = await getEditor(container);

    expect(markdownOf(editor)).toBe(SKILL_BODY);
    // tiptap-markdown re-parses the initial content once on create, which may
    // emit; it must never hand back a normalised copy of what was loaded.
    for (const [markdown] of onChange.mock.calls) expect(markdown).toBe(SKILL_BODY);
  });

  it('does not emit onChange when the value changes from outside', async () => {
    const onChange = vi.fn();
    const { container, rerender } = renderEditor('first skill', onChange);
    const editor = await getEditor(container);
    onChange.mockClear();

    rerender(h(Theme, null, h(MarkdownEditor, { value: SKILL_BODY, onChange })));

    await waitFor(() => expect(markdownOf(editor)).toBe(SKILL_BODY));
    expect(onChange).not.toHaveBeenCalled();
  });

  it('bolds the selection from the toolbar and keeps the button state in step with the caret', async () => {
    const { container, onChange } = renderEditor('alpha beta');
    const editor = await getEditor(container);
    const bold = () => toolbarButton(container, 'format_bold');

    act(() => {
      editor.commands.setTextSelection({ from: 1, to: 6 });
    });
    fireEvent.click(bold());

    await waitFor(() => expect(onChange).toHaveBeenLastCalledWith('**alpha** beta'));
    await waitFor(() => expect(bold().getAttribute('aria-pressed')).toBe('true'));

    act(() => {
      editor.commands.setTextSelection(9);
    });
    await waitFor(() => expect(bold().getAttribute('aria-pressed')).toBe('false'));
  });

  it('configures a single link extension that does not open on click and autolinks', async () => {
    const { container } = renderEditor('text');
    const editor = await getEditor(container);

    const links = editor.extensionManager.extensions.filter((e) => e.name === 'link');
    expect(links).toHaveLength(1);
    expect(links[0].options).toMatchObject({ openOnClick: false, autolink: true });
  });

  it('has no underline mark, since markdown has no syntax to save it', async () => {
    const { container } = renderEditor('text');
    const editor = await getEditor(container);

    expect(editor.schema.marks.underline).toBeUndefined();
  });
});

// A table, an image and a task list have no node in this editor: parsing them would flatten or drop them.
const UNREPRESENTABLE_BODY = [
  '# Report rules',
  '',
  '| Region | Owner | SLA |',
  '| --- | --- | --- |',
  '| North | Asha | 4h |',
  '',
  '![logo](https://example.com/logo.png)',
  '',
  '- [ ] check totals',
  '',
  'Line<br/>break and <b>bold</b>.',
  '',
  '> quoted line',
].join('\n');

describe('MarkdownEditor keeps what the author did not change', () => {
  it('shows a body it cannot represent as markdown source, with a warning, and never rewrites it', async () => {
    const onChange = vi.fn();
    // The drawer opens on an empty form and loads the skill into it.
    const { container, rerender } = renderEditor('', onChange);
    await getEditor(container);
    rerender(h(Theme, null, h(MarkdownEditor, { value: UNREPRESENTABLE_BODY, onChange })));

    const source = await waitFor(() => {
      const el = container.querySelector('textarea');
      expect(el).not.toBeNull();
      return el as HTMLTextAreaElement;
    });
    expect(source.value).toBe(UNREPRESENTABLE_BODY);
    expect(container.querySelector('[role="note"]')).not.toBeNull();
    expect(onChange).not.toHaveBeenCalled();

    fireEvent.change(source, { target: { value: `${UNREPRESENTABLE_BODY}\n\nmore` } });
    expect(onChange).toHaveBeenLastCalledWith(`${UNREPRESENTABLE_BODY}\n\nmore`);
  });

  it('starts in source mode when mounted with such a body', async () => {
    const { container, onChange } = renderEditor(UNREPRESENTABLE_BODY);
    await waitFor(() => expect(container.querySelector('textarea')?.value).toBe(UNREPRESENTABLE_BODY));
    expect(onChange).not.toHaveBeenCalled();
  });

  it('keeps inline HTML and a final blockquote as written, in the rich editor', async () => {
    const body = '# Notes\n\nLine<br/>break and <b>bold</b>.\n\n> quoted line';
    const { container, onChange } = renderEditor(body);
    const editor = await getEditor(container);

    expect(markdownOf(editor)).toBe(body);
    expect(container.querySelector('textarea')).toBeNull();
    expect(onChange).not.toHaveBeenCalled();
  });

  it('stores typed < and > as typed', async () => {
    const { container, onChange } = renderEditor('');
    const editor = await getEditor(container);

    act(() => {
      editor.view.dispatch(editor.state.tr.insertText('if a < b and c > d use <b>'));
    });
    await waitFor(() => expect(onChange).toHaveBeenLastCalledWith('if a < b and c > d use <b>'));
  });

  it('reads pasted markdown as markdown instead of escaping it', async () => {
    const { container, onChange } = renderEditor('');
    const editor = await getEditor(container);

    const text = '## Heading\n\n- item';
    fireEvent.paste(editor.view.dom, {
      clipboardData: { getData: (type: string) => (type === 'text/plain' ? text : '') },
    });
    await waitFor(() => expect(onChange).toHaveBeenLastCalledWith('## Heading\n\n- item'));
  });

  it('keeps pasted markdown the editor cannot show, in source mode', async () => {
    const { container, onChange } = renderEditor('Intro');
    const editor = await getEditor(container);

    const text = 'See ![logo](https://example.com/logo.png) now';
    fireEvent.paste(editor.view.dom, {
      clipboardData: { getData: (type: string) => (type === 'text/plain' ? text : '') },
    });
    await waitFor(() => expect(onChange).toHaveBeenLastCalledWith(expect.stringContaining(text)));
    expect(onChange.mock.lastCall?.[0]).toContain('Intro');
    expect(container.querySelector('textarea')).not.toBeNull();
  });

  it('splits the bold around such a paste instead of carrying it over the paste', async () => {
    const { container, onChange } = renderEditor('**foobar**');
    const editor = await getEditor(container);
    act(() => {
      editor.commands.setTextSelection(4); // after "foo"
    });

    const text = '![x](https://example.com/x.png)\n\nmore';
    fireEvent.paste(editor.view.dom, {
      clipboardData: { getData: (type: string) => (type === 'text/plain' ? text : '') },
    });
    await waitFor(() => expect(onChange).toHaveBeenLastCalledWith(`**foo**${text}**bar**`));
  });

  it('puts the caret in the source box right after such a paste', async () => {
    const onChange = vi.fn();
    const { container, rerender } = renderEditor('Intro', onChange);
    const editor = await getEditor(container);
    act(() => {
      editor.commands.setTextSelection(6); // after "Intro"
    });

    const text = ' ![logo](https://example.com/logo.png)';
    fireEvent.paste(editor.view.dom, {
      clipboardData: { getData: (type: string) => (type === 'text/plain' ? text : '') },
    });
    await waitFor(() => expect(onChange).toHaveBeenCalled());
    const pasted = onChange.mock.lastCall?.[0] as string;
    rerender(h(Theme, null, h(MarkdownEditor, { value: pasted, onChange })));

    const source = await waitFor(() => {
      const el = container.querySelector('textarea');
      expect(el).not.toBeNull();
      return el as HTMLTextAreaElement;
    });
    await waitFor(() => expect(document.activeElement).toBe(source));
    expect(source.selectionStart).toBe(pasted.indexOf(text) + text.length);
  });

  it('saves a space typed at the end of the body', async () => {
    const { container, onChange } = renderEditor('hello');
    const editor = await getEditor(container);

    act(() => {
      editor.view.dispatch(editor.state.tr.insertText(' ', 6));
    });
    await waitFor(() => expect(onChange).toHaveBeenLastCalledWith('hello '));
  });
});
