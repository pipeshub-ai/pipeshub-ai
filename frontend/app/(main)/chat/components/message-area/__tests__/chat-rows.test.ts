import { afterEach, describe, expect, it } from 'vitest';
import { answersIn, lastRowAbove, rowsWith } from '../chat-rows';

afterEach(() => {
  document.body.innerHTML = '';
});

/** A chat of `count` answers 100 px high, each with another chat's row quoted inside, and a day line between them. */
function chat(count: number): HTMLElement {
  const scroller = document.createElement('div');
  scroller.innerHTML = `<div><section><h2>Today</h2>${Array.from({ length: count }, (_, i) => `<div data-answer-id="a${i}" data-row="${i}"><blockquote data-answer-id="quoted">words</blockquote></div><hr>`).join('')}</section></div>`;
  return scroller;
}

describe('the rows of a chat', () => {
  it('are the ones beside each other, never one inside another', () => {
    const scroller = chat(3);
    expect(rowsWith(scroller, 'data-answer-id').map((row) => row.dataset.answerId)).toEqual(['a0', 'a1', 'a2']);
    expect(rowsWith(scroller, 'data-landmark')).toEqual([]);
  });

  it('are asked for their place only as often as finding the one being read takes', () => {
    const scroller = chat(400);
    let asked = 0;
    for (const row of scroller.querySelectorAll<HTMLElement>('[data-row]')) {
      row.getBoundingClientRect = () => {
        asked += 1;
        return { top: Number(row.dataset.row) * 100 - 20_000 } as DOMRect;
      };
    }
    const answers = answersIn(scroller);
    expect(answers[lastRowAbove(answers.length, (i) => answers[i].top, 350)].key).toBe('a203');
    expect(asked).toBeLessThan(20);
    asked = 0;
    expect(answers[lastRowAbove(answers.length, (i) => answers[i].top, 19_700)].key).toBe('a397');
    expect(asked).toBeLessThan(5);
  });

  it.each([[-1, -1], [0, 0], [99, 0], [100, 1], [250, 2], [900, 3]])('the last at or above %i is row %i', (line, row) => {
    expect(lastRowAbove(4, (i) => i * 100, line)).toBe(row);
  });
});
