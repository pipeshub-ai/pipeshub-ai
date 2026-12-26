import React, { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import { SearchableCheckboxDropdown } from '../searchable-checkbox-dropdown';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

const OPTIONS = [
  { id: 'u1', label: 'Rita Reader' },
  { id: 'u2', label: 'Walter Writer' },
];

function Picker() {
  const [ids, setIds] = useState<string[]>([]);
  return (
    <>
      <SearchableCheckboxDropdown options={OPTIONS} selectedIds={ids} onSelectionChange={setIds} placeholder="Pick people" />
      <output>{ids.join(',')}</output>
    </>
  );
}

// The name also holds the avatar's initials.
const row = (name: string) => screen.getByRole('checkbox', { name: new RegExp(name) });
const press = (key: string) => fireEvent.keyDown(document.activeElement as Element, { key });

beforeEach(() => {
  installBrowserShims();
  render(<Picker />);
  fireEvent.click(screen.getByText('Pick people'));
  screen.getByRole('textbox').focus();
});
afterEach(cleanup);

describe('SearchableCheckboxDropdown with the keyboard', () => {
  it('type a name, Down, Enter picks the person; Space takes them off again', () => {
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'wal' } });
    press('ArrowDown');
    expect(document.activeElement).toBe(row('Walter Writer'));
    press('Enter');
    expect(screen.getByRole('status').textContent).toBe('u2');
    expect(row('Walter Writer').getAttribute('aria-checked')).toBe('true');
    press(' ');
    expect(screen.getByRole('status').textContent).toBe('');
  });

  it('Down and Up move through the list, stop at its end, and Up from the first row goes back to the field', () => {
    press('ArrowDown');
    press('ArrowDown');
    press('ArrowDown');
    expect(document.activeElement).toBe(row('Walter Writer'));
    press('ArrowUp');
    expect(document.activeElement).toBe(row('Rita Reader'));
    press('ArrowUp');
    expect(document.activeElement).toBe(screen.getByRole('textbox'));
  });
});
