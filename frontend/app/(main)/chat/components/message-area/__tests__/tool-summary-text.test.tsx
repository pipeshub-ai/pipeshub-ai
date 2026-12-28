import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { ToolSummaryText } from '../tool-result';

describe('ToolSummaryText', () => {
  it('keeps its text on the page when the chat around it draws again, so a selection in it stays', () => {
    const summary = () => (
      <Theme>
        <ToolSummaryText content={'Retrieved 2 documents\n\n- Doc A\n- Doc B'} />
      </Theme>
    );
    const { rerender } = render(summary());
    const drawn = [screen.getByText('Retrieved 2 documents'), screen.getByText('Doc A')];
    rerender(summary());
    expect(drawn.map((el) => el.isConnected)).toEqual([true, true]);
  });
});
