import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import { SearchableCheckboxDropdown } from '../searchable-checkbox-dropdown';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

const OPTIONS = [
  { id: 'u1', label: 'Rita Reader', subtitle: 'rita@x.com' },
  { id: 'u2', label: 'Walter Writer', subtitle: 'walter@x.com' },
];

beforeEach(() => installBrowserShims());
afterEach(cleanup);

describe('SearchableCheckboxDropdown by keyboard', () => {
  it('opens, picks a person and closes without a mouse', async () => {
    const onChange = vi.fn();
    render(<SearchableCheckboxDropdown options={OPTIONS} selectedIds={['u1']} onSelectionChange={onChange} placeholder="Pick people" />);
    const opener = screen.getByRole('button', { name: 'Pick people' });
    fireEvent.click(opener); // what Enter does on a button
    expect(opener.getAttribute('aria-expanded')).toBe('true');

    expect(screen.getByRole('checkbox', { name: /Rita Reader/ }).getAttribute('aria-checked')).toBe('true');
    const walter = screen.getByRole('checkbox', { name: /Walter Writer/ });
    expect(walter.tabIndex).toBe(0);
    walter.focus();
    fireEvent.keyDown(walter, { key: ' ' });
    expect(onChange).toHaveBeenCalledWith(['u1', 'u2']);

    fireEvent.keyDown(walter, { key: 'Escape' });
    expect(screen.queryByRole('checkbox')).toBeNull();
    expect(document.activeElement).toBe(opener);
  });
});

describe('SearchableCheckboxDropdown Escape', () => {
  it('closes only the open list and leaves the Escape handled for the panel around it', () => {
    const panelEscape = vi.fn();
    const onWindowKey = (e: KeyboardEvent) => {
      // The workspace panel closes on an Escape nobody handled.
      if (e.key === 'Escape' && !e.defaultPrevented) panelEscape();
    };
    window.addEventListener('keydown', onWindowKey);
    try {
      render(
        <SearchableCheckboxDropdown options={OPTIONS} selectedIds={[]} onSelectionChange={() => undefined} placeholder="Pick people" />
      );
      fireEvent.click(screen.getByText('Pick people'));
      expect(screen.getByText('Rita Reader')).toBeTruthy();

      // Focus is not in the list (a row was clicked): the Escape still belongs to the list.
      fireEvent.keyDown(document.body, { key: 'Escape' });
      expect(screen.queryByText('Rita Reader')).toBeNull();
      expect(panelEscape).not.toHaveBeenCalled();

      // With the list closed, the next Escape is the panel's.
      fireEvent.keyDown(document.body, { key: 'Escape' });
      expect(panelEscape).toHaveBeenCalledTimes(1);

      // An Escape from another layer (a menu in the same panel) is that layer's, even with the list open.
      fireEvent.click(screen.getByText('Pick people'));
      const menu = document.createElement('div');
      menu.tabIndex = -1;
      document.body.appendChild(menu);
      const menuEscape = vi.fn((e: KeyboardEvent) => expect(e.defaultPrevented).toBe(false));
      menu.addEventListener('keydown', menuEscape);
      fireEvent.keyDown(menu, { key: 'Escape' });
      expect(menuEscape).toHaveBeenCalledTimes(1);
      expect(screen.getByText('Rita Reader')).toBeTruthy();
      menu.remove();
    } finally {
      window.removeEventListener('keydown', onWindowKey);
    }
  });

});
