import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { citedAnswer } from '../../../utils/cited-answer';
import { repairStreamingMarkdown } from '../../../utils/repair-streaming-markdown';
import { AnswerContent } from '../answer-content';

const MAPS = { citations: {}, sources: {}, sourcesOrder: [], citationsOrder: {} };
const ROWS = Array.from({ length: 6 }, (_, i) => `| Task ${i + 1} is here | Priya Nair | At risk |`);
const ANSWER = ['Here is the plan.', '', '| Task | Owner | Status |', '| --- | --- | --- |', ...ROWS, '', 'That is all.'].join('\n');

describe('a table while it is written', () => {
  let now = 0;
  let frames: FrameRequestCallback[] = [];
  beforeEach(() => {
    now = 1000;
    frames = [];
    vi.spyOn(performance, 'now').mockImplementation(() => now);
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => frames.push(cb));
    vi.stubGlobal('cancelAnimationFrame', () => {});
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  });
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it.each([['words', /\s*\S+/g], ['pieces of three letters', /[\s\S]{1,3}/g]])('its rows only come, each whole, in %s', (_name, pieces) => {
    // As the chat draws a streaming answer: repaired, cited, then paced.
    const view = (text: string, isStreaming: boolean) => (
      <Theme>
        <AnswerContent
          content={isStreaming ? citedAnswer(repairStreamingMarkdown(text), MAPS, { streaming: true }).text : text}
          citationMaps={MAPS}
          isStreaming={isStreaming}
        />
      </Theme>
    );
    const { container, rerender } = render(view('', true));
    const seen: number[] = [];
    let text = '';
    for (const piece of ANSWER.match(pieces)!) {
      text += piece;
      rerender(view(text, true));
      for (let i = 0; i < 2; i += 1) {
        now += 16;
        act(() => {
          const pending = frames;
          frames = [];
          for (const cb of pending) cb(now);
        });
        const rows = [...container.querySelectorAll('tbody tr')];
        for (const row of rows) expect([...row.querySelectorAll('td')].every((cell) => cell.textContent?.trim())).toBe(true);
        seen.push(rows.length);
      }
    }
    expect(seen.filter((n, i) => i > 0 && n < seen[i - 1])).toEqual([]);
    rerender(view(ANSWER, false));
    expect(container.querySelectorAll('tbody tr')).toHaveLength(ROWS.length);
  });
});
