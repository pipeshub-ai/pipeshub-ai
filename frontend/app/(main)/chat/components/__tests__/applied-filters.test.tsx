import React from 'react';
import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { AppliedFilters } from '../applied-filters';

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
});
