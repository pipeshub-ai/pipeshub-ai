import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

let mobile = true;
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => mobile }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (k: string) => k, i18n: { language: 'en-US' } }),
  initReactI18next: { type: '3rdParty', init: () => undefined },
}));

const { FilterDropdown } = await import('../filter-dropdown');
const { MOBILE_SHEET_Z_INDEX } = await import('../mobile-bottom-sheet');

afterEach(() => cleanup());

function open() {
  render(
    <Theme>
      <FilterDropdown label="Author" options={[{ value: 'a', label: 'Arjun Rao' }]} selectedValues={[]} onSelectionChange={() => undefined} />
    </Theme>,
  );
  fireEvent.click(screen.getByRole('button', { name: /Author/ }));
  return screen.getByText('Arjun Rao').closest('[data-radix-popper-content-wrapper], .rt-PopoverContent') as HTMLElement;
}

describe('FilterDropdown inside a phone bottom sheet', () => {
  it('opens its list above the sheet, so the options can be tapped', () => {
    mobile = true;
    const content = open();
    const z = Number(getComputedStyle(content.closest('.rt-PopoverContent') as HTMLElement).zIndex);
    expect(z).toBeGreaterThan(MOBILE_SHEET_Z_INDEX);
  });

  it('on a wide screen it adds no stacking level of its own', () => {
    mobile = false;
    const content = open();
    expect((content.closest('.rt-PopoverContent') as HTMLElement).style.zIndex).toBe('');
  });
});
