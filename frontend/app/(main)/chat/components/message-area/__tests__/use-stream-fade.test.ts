import { describe, expect, it } from 'vitest';
import { textRanges } from '../use-stream-fade';

describe('textRanges', () => {
  it('maps text offsets onto the text nodes they fall in, across elements', () => {
    const root = document.createElement('div');
    root.innerHTML = '<p>Hello <b>big</b> world</p><p>next</p>';
    const text = (r: Range) => r.toString();
    expect(textRanges(root, [[4, 8]]).map(text)).toEqual(['o bi']);
    expect(textRanges(root, [[0, 2], [10, 17]]).map(text)).toEqual(['He', 'worldne']);
    expect(textRanges(root, [[15, 19]]).map(text)).toEqual(['next']);
    expect(textRanges(root, [])).toEqual([]);
  });
});
