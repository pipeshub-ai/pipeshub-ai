import React from 'react';
import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { AppliedFilters } from '../applied-filters';
import { useChatStore } from '../../store';

afterEach(() => cleanup());

describe('AppliedFilters', () => {
  it('opens any chip on click or Enter, with its node type (filters saved without one fall back to their kind)', () => {
    const onOpenNode = vi.fn();
    const file = { id: 'r1', name: 'notes.png', nodeType: 'record', connector: 'KB', mimeType: 'image/png' };
    render(
      React.createElement(
        Theme,
        null,
        React.createElement(AppliedFilters, {
          appliedFilters: {
            apps: [],
            kb: [{ id: 'k1', name: 'Handbook', nodeType: '', connector: 'KB' }],
            records: [file, { id: 'f1', name: 'Specs', nodeType: 'folder', connector: 'KB' }],
          },
          onOpenNode,
        })
      )
    );
    const chip = screen.getByRole('button', { name: 'notes.png' });
    fireEvent.click(chip);
    fireEvent.keyDown(chip, { key: 'Enter' });
    expect(onOpenNode).toHaveBeenCalledTimes(2);
    expect(onOpenNode).toHaveBeenLastCalledWith(file);
    fireEvent.click(screen.getByRole('button', { name: 'Specs' }));
    expect(onOpenNode).toHaveBeenLastCalledWith(expect.objectContaining({ id: 'f1', nodeType: 'folder' }));
    fireEvent.click(screen.getByRole('button', { name: 'Handbook' }));
    expect(onOpenNode).toHaveBeenLastCalledWith(expect.objectContaining({ id: 'k1', nodeType: 'app' }));
  });

  it('names a chip stored by id alone (a scope an API caller sent) from what the session knows, else by its id', () => {
    useChatStore.setState({
      collectionNamesCache: { 'kb-1': 'Handbook' },
      agentChatConnectors: [{ id: 'jira-1', label: 'Jira', connectorKind: 'JIRA' }],
    });
    try {
      render(
        React.createElement(
          Theme,
          null,
          React.createElement(AppliedFilters, {
            appliedFilters: { kb: [{ id: 'kb-1' }, { id: 'kb-2' }], apps: [{ id: 'jira-1' }] } as never,
            onOpenNode: vi.fn(),
          })
        )
      );
      expect(screen.getByRole('button', { name: 'Handbook' })).toBeTruthy();
      expect(screen.getByRole('button', { name: 'Jira' })).toBeTruthy();
      expect(screen.getByRole('button', { name: 'kb-2' })).toBeTruthy();
    } finally {
      useChatStore.setState({ collectionNamesCache: {}, agentChatConnectors: [] });
    }
  });
});
