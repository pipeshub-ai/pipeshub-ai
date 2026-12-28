import React, { useEffect } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { useMovableNode } from '../use-movable-node';

const mounted = vi.fn();
function Box({ rich }: { rich?: boolean }) {
  useEffect(() => {
    mounted();
  }, []);
  return rich ? (
    <div role="textbox" aria-label="box" contentEditable suppressContentEditableWarning tabIndex={0}>
      please bring
    </div>
  ) : (
    <textarea aria-label="box" />
  );
}

type Spot = 'under the page' | 'in the list' | 'nowhere';
/** Two places as a chat page has them: a parent each, never both. */
function Page({ spot, rich }: { spot: Spot; rich?: boolean }) {
  const { place, node } = useMovableNode(<Box rich={rich} />);
  return (
    <main>
      {spot === 'in the list' && <section aria-label="list"><div>{place}</div></section>}
      {spot === 'under the page' && <footer aria-label="page foot">{place}</footer>}
      <button type="button">Elsewhere</button>
      {node}
    </main>
  );
}

const box = () => screen.getByRole<HTMLTextAreaElement>('textbox', { name: 'box' });
/** Keys go to whatever has the focus, and to nobody when nothing has it. */
const type = (letters: string) => {
  const field = document.activeElement;
  if (field instanceof HTMLTextAreaElement) field.setRangeText(letters, field.selectionStart, field.selectionEnd, 'end');
};

afterEach(() => {
  cleanup();
  mounted.mockClear();
  delete (HTMLElement.prototype as { moveBefore?: unknown }).moveBefore;
});

describe('useMovableNode', () => {
  it('moves the box itself: what is typed before and after the move is all there, and it is drawn once', () => {
    const view = render(<Page spot="under the page" />);
    const before = box();
    before.focus();
    type('please ');
    view.rerender(<Page spot="in the list" />);
    expect(box()).toBe(before);
    expect(screen.getByRole('region', { name: 'list' }).contains(before)).toBe(true);
    // No click in between: the next key goes where the person was typing.
    type('bring');
    expect(before.value).toBe('please bring');
    view.rerender(<Page spot="under the page" />);
    type(' the boxes');
    expect(box().value).toBe('please bring the boxes');
    expect(mounted).toHaveBeenCalledTimes(1);
  });

  it('leaves the caret where it was, in a field and in rich text', () => {
    const view = render(<Page spot="under the page" />);
    box().value = 'please bring';
    box().focus();
    box().setSelectionRange(3, 6);
    view.rerender(<Page spot="in the list" />);
    expect(document.activeElement).toBe(box());
    expect([box().selectionStart, box().selectionEnd]).toEqual([3, 6]);
    view.unmount();

    const richView = render(<Page spot="under the page" rich />);
    const words = box().firstChild as Text;
    box().focus();
    document.getSelection()?.setBaseAndExtent(words, 6, words, 6);
    richView.rerender(<Page spot="in the list" rich />);
    expect(document.activeElement).toBe(box());
    const caret = document.getSelection();
    expect([caret?.anchorNode, caret?.anchorOffset]).toEqual([words, 6]);
  });

  it('leaves the caret in rich text where it was, also in a browser that moves a box whole: the focus stays, the caret does not', () => {
    const moveBefore = function (this: HTMLElement, node: Node, child: Node | null) {
      const focused = document.activeElement as HTMLElement;
      this.insertBefore(node, child);
      focused.focus();
      document.getSelection()?.collapse(this, 0);
    };
    Object.assign(HTMLElement.prototype, { moveBefore });
    const view = render(<Page spot="under the page" rich />);
    const words = box().firstChild as Text;
    box().focus();
    document.getSelection()?.setBaseAndExtent(words, 6, words, 6);
    view.rerender(<Page spot="in the list" rich />);
    expect(document.activeElement).toBe(box());
    const caret = document.getSelection();
    expect([caret?.anchorNode, caret?.anchorOffset]).toEqual([words, 6]);
  });

  it('takes the focus from nobody', () => {
    const view = render(<Page spot="under the page" />);
    const other = screen.getByRole('button', { name: 'Elsewhere' });
    other.focus();
    view.rerender(<Page spot="in the list" />);
    expect(document.activeElement).toBe(other);
  });

  it('waits unseen while no place shows it, and has its text and focus when one does, unless the person went elsewhere', () => {
    const view = render(<Page spot="under the page" />);
    box().focus();
    type('please');
    view.rerender(<Page spot="nowhere" />);
    expect(screen.queryByRole('textbox', { name: 'box' })).toBeNull();
    view.rerender(<Page spot="in the list" />);
    type(' bring');
    expect(box().value).toBe('please bring');

    view.rerender(<Page spot="nowhere" />);
    const other = screen.getByRole('button', { name: 'Elsewhere' });
    other.focus();
    view.rerender(<Page spot="in the list" />);
    expect(document.activeElement).toBe(other);
    expect(mounted).toHaveBeenCalledTimes(1);
  });

  it('is moved whole where the browser can do that', () => {
    const moveBefore = vi.fn(function (this: HTMLElement, node: Node, child: Node | null) {
      this.insertBefore(node, child);
    });
    Object.assign(HTMLElement.prototype, { moveBefore });
    const view = render(<Page spot="under the page" />);
    moveBefore.mockClear();
    view.rerender(<Page spot="in the list" />);
    // To where it waits, and on to its new place.
    expect(moveBefore).toHaveBeenCalledTimes(2);
    expect(screen.getByRole('region', { name: 'list' }).contains(box())).toBe(true);
  });
});
