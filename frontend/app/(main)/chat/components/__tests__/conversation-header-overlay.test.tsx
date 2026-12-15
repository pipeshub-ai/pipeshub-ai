import React from 'react';
import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { ConversationHeaderOverlay } from '../conversation-header-overlay';

const share = <span data-testid="share">Share</span>;

function box(testId: string): HTMLElement {
  return screen.getByTestId(testId).parentElement as HTMLElement;
}

describe('ConversationHeaderOverlay', () => {
  afterEach(() => {
    cleanup();
  });

  it('pins the share group top-right, centred in the chat top bar', () => {
    render(<ConversationHeaderOverlay conversationId="c1" shareGroup={share} />);

    const row = box('share');
    expect(row.style.position).toBe('absolute');
    expect(row.style.top).toBe('0px');
    expect(row.style.height).toBe('var(--space-7)');
    expect(row.style.right).toBe('16px');
    expect(row.lastElementChild).toBe(screen.getByTestId('share'));
  });

  it('puts the Background agents button first in the row, before the share group', () => {
    const agents = <button type="button" data-testid="agents">Background agents</button>;
    render(<ConversationHeaderOverlay conversationId="c1" shareGroup={share} backgroundAgents={agents} />);

    expect(box('agents').firstElementChild).toBe(screen.getByTestId('agents'));
    expect(box('share')).toBe(box('agents'));
  });

  it('renders nothing when there is neither', () => {
    const { container } = render(
      <ConversationHeaderOverlay conversationId={null} shareGroup={null} />,
    );

    expect(container.innerHTML).toBe('');
  });

  it('shows the temporary-chat toggle in the same top-right row', () => {
    const toggle = <span data-testid="temporary">Temporary</span>;
    render(
      <ConversationHeaderOverlay
        conversationId={null}
        agentChip={null}
        shareGroup={null}
        temporaryToggle={toggle}
      />,
    );

    expect(screen.getByTestId('temporary')).toBeTruthy();
    expect(box('temporary').style.right).toBe('16px');
  });
});
