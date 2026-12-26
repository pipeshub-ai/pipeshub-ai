import React from 'react';
import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

import { useChatStore } from '../../../store';
import { useAnswerPanelStore } from '../answer-panel-store';
import { SourcesButton } from '../sources-button';

const initialChatState = useChatStore.getState();
let slotId = '';
beforeEach(() => {
  useChatStore.setState(initialChatState, true);
  useAnswerPanelStore.setState({ panelOpen: undefined });
  slotId = useChatStore.getState().createSlot('conv-1');
});
afterEach(() => cleanup());

describe('SourcesButton', () => {
  it('with no sources, shows a plain document mark (not an info mark that reads as a warning) and the word', () => {
    render(<Theme><SourcesButton slotId={slotId} connectors={[]} /></Theme>);
    const button = screen.getByTestId('answer-sources');
    expect(screen.getByTestId('answer-sources-none').textContent).toBe('description');
    expect(button.textContent).not.toContain('info');
    expect(button.textContent).toContain('Sources');
  });

  it('with no sources, still opens the column beside the chat', () => {
    render(<Theme><SourcesButton slotId={slotId} connectors={[]} /></Theme>);
    fireEvent.click(screen.getByTestId('answer-sources'));
    expect(useAnswerPanelStore.getState().panelOpen).toBe(true);
  });
});
