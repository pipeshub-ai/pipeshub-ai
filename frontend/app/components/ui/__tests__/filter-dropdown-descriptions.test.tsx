import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import '@/lib/__tests__/test-i18n';
import { FilterDropdown, type FilterOption } from '../filter-dropdown';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));

afterEach(cleanup);

const OPTIONS: FilterOption[] = [
  { value: 'file', label: 'File', description: 'Uploaded files and generated artifacts.' },
  { value: 'folder', label: 'Folder', description: 'Folders in a collection.' },
];

describe('FilterDropdown option descriptions', () => {
  it.each(['multiple', 'single'] as const)(
    'shows the description on hover and finds an option by it (%s)',
    async (selectionMode) => {
      render(
        <Theme>
          <FilterDropdown
            label="Type"
            options={OPTIONS}
            selectedValues={[]}
            onSelectionChange={() => {}}
            selectionMode={selectionMode}
            searchable
          />
        </Theme>,
      );
      fireEvent.click(screen.getByRole('button', { name: /Type/ }));
      expect((await screen.findByText('File')).closest('[title]')?.getAttribute('title')).toBe(
        'Uploaded files and generated artifacts.',
      );

      fireEvent.change(screen.getByRole('textbox'), { target: { value: 'artifact' } });
      expect(screen.getByText('File')).toBeTruthy();
      expect(screen.queryByText('Folder')).toBeNull();
    },
  );
});

describe('FilterDropdown list height', () => {
  it.each([
    [undefined, '200px'],
    ['480px', '480px'],
  ])('with listMaxHeight %s the list scrolls past %s', async (listMaxHeight, expected) => {
    render(
      <Theme>
        <FilterDropdown
          label="Type"
          options={OPTIONS}
          selectedValues={[]}
          onSelectionChange={() => {}}
          listMaxHeight={listMaxHeight}
        />
      </Theme>,
    );
    fireEvent.click(screen.getByRole('button', { name: /Type/ }));
    const list = (await screen.findByText('File')).closest<HTMLElement>('.no-scrollbar');
    expect(list?.style.maxHeight).toBe(expected);
  });
});
