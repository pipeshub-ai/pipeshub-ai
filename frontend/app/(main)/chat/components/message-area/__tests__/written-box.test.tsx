import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render } from '@testing-library/react';
import { GOES_ALONG_ATTR } from '../keep-on-screen';
import { WritingContext, WrittenBox } from '../written-box';

/** jsdom has no layout: a box 480 high, and `height` of text in it. */
const HIGH = 480;
let height = 100;
let grown: (() => void)[] = [];

beforeEach(() => {
  height = 100;
  grown = [];
  vi.stubGlobal('ResizeObserver', class {
    constructor(private readonly told: () => void) {}
    observe() {
      grown.push(this.told);
    }
    unobserve() {}
    disconnect() {
      grown = grown.filter((told) => told !== this.told);
    }
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function draw({ writing = true, along = true } = {}) {
  const view = (now: boolean) => (
    <div className="chat-message-scroll" {...{ [GOES_ALONG_ATTR]: along ? '' : undefined }}>
      <WritingContext.Provider value={now}>
        <WrittenBox data-testid="box"><pre>code</pre></WrittenBox>
      </WritingContext.Provider>
    </div>
  );
  const drawn = render(view(false));
  const box = drawn.getByTestId('box');
  let top = 0;
  Object.defineProperties(box, {
    clientHeight: { get: () => Math.min(HIGH, height) },
    scrollHeight: { get: () => height },
    scrollTop: { get: () => top, set: (to: number) => (top = Math.max(0, Math.min(to, height - Math.min(HIGH, height)))) },
  });
  drawn.rerender(view(writing));
  return {
    box,
    /** The text gets as high as `to`, and the box is told in the same frame. */
    write: (to: number) => {
      height = to;
      grown.forEach((told) => told());
    },
    scroll: (to: number) => {
      box.scrollTop = to;
      fireEvent.scroll(box);
    },
    end: () => drawn.rerender(view(false)),
  };
}

describe('a box that is taller inside than it may be', () => {
  it('keeps its newest line in sight while the answer is written', () => {
    const { box, write } = draw();
    write(400);
    expect(box.scrollTop).toBe(0);
    write(600);
    expect(box.scrollTop).toBe(120);
    write(900);
    expect(box.scrollTop).toBe(420);
  });

  it('stays where the reader scrolls it, and goes on once they are back at its end', () => {
    const { box, write, scroll } = draw();
    write(900);
    scroll(419);
    write(1200);
    expect(box.scrollTop).toBe(419);
    scroll(720);
    write(1300);
    expect(box.scrollTop).toBe(820);
  });

  it('stays at its start in a chat that does not go along with the writing', () => {
    const { box, write } = draw({ along: false });
    write(900);
    expect(box.scrollTop).toBe(0);
  });

  it('is never moved in an answer that was done when it was opened', () => {
    const { box, write } = draw({ writing: false });
    write(900);
    expect(box.scrollTop).toBe(0);
  });

  it('is not moved any more once its answer is done, whatever changes its size', () => {
    const { box, write, end } = draw();
    write(900);
    end();
    write(1200);
    expect(box.scrollTop).toBe(420);
  });
});
