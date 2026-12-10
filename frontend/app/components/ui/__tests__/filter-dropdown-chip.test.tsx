/**
 * TS-UIS-04 and the keyboard part of TS-A11Y-02: a filter chip with one value names it ("Author is Priya Shah", with
 * the option's mark); from two values on it shows the count and a plural label that each locale words its own way.
 * Its clear (✕) is a real button named "Clear Author filter", and focus lands on the unset chip after it.
 */
import React, { useState } from 'react';
import { describe, it, expect, afterEach, beforeAll, afterAll, vi } from 'vitest';
import { render, screen, cleanup, fireEvent, act } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { i18n } from '@/lib/i18n';
import { FilterDropdown, type FilterOption } from '../filter-dropdown';
import { PersonMark } from '../person-mark';

vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));

const OPTIONS: FilterOption[] = [
  { value: 'u-priya', label: 'Priya Shah', customIcon: <PersonMark name="Priya Shah" size={16} /> },
  { value: 'u-arjun', label: 'Arjun Rao', customIcon: <PersonMark name="Arjun Rao" size={16} /> },
  { value: 'u-mei', label: 'Mei Lin', customIcon: <PersonMark name="Mei Lin" size={16} /> },
];

function Harness({ initial }: { initial: string[] }) {
  const [values, setValues] = useState(initial);
  return (
    <Theme>
      <FilterDropdown
        label="Author"
        icon="person"
        options={OPTIONS}
        selectedValues={values}
        onSelectionChange={setValues}
        pluralLabel={(count) => i18n.t('search.filters.authorsPlural', { count })}
      />
    </Theme>
  );
}

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});
afterAll(async () => {
  await i18n.changeLanguage('en-US');
});
afterEach(() => cleanup());

describe('FilterDropdown chip', () => {
  it('one value names itself', () => {
    const { container } = render(<Harness initial={['u-priya']} />);
    expect(screen.getByText('Author')).toBeTruthy();
    expect(screen.getByText('is')).toBeTruthy();
    expect(screen.getByText('Priya Shah')).toBeTruthy();
    expect(screen.queryByText('is any of')).toBeNull();
    // Her mark sits in the chip, and no "1" count badge does.
    const trigger = screen.getByRole('button', { name: 'Author is Priya Shah' });
    expect([...trigger.querySelectorAll('[aria-hidden="true"]')].map((el) => el.textContent)).toContain('PS');
    expect(container.textContent).toContain('PS');
    expect(screen.queryByText('1')).toBeNull();
  });

  it('two values show count with plural', () => {
    render(<Harness initial={['u-priya', 'u-arjun']} />);
    expect(screen.getByText('is any of')).toBeTruthy();
    expect(screen.getByText('2')).toBeTruthy();
    expect(screen.getByText('Authors')).toBeTruthy();
    expect(screen.queryByText('Priya Shah')).toBeNull();
  });

  it.each([
    ['cs-CZ', 2, 'Autoři'],
    ['cs-CZ', 5, 'Autorů'],
    ['es-ES', 2, 'Autores'],
    ['de-DE', 2, 'Autoren'],
    ['ko-KR', 2, '작성자'],
  ])('words the plural label for %s with %i values', async (lang, n, word) => {
    await act(async () => {
      await i18n.changeLanguage(lang);
    });
    const many = Array.from({ length: n }, (_, i) => OPTIONS[i % OPTIONS.length].value + (i >= OPTIONS.length ? `-${i}` : ''));
    render(<Harness initial={many} />);
    expect(screen.getByText(String(n))).toBeTruthy();
    expect(screen.getByText(word)).toBeTruthy();
    await act(async () => {
      await i18n.changeLanguage('en-US');
    });
  });

  it('every locale has a plural form for each count it can see', () => {
    const langs = Object.keys(i18n.options.resources ?? {});
    expect(langs.length).toBe(10);
    for (const lang of langs) {
      for (const n of [1, 2, 3, 5, 21]) {
        const word = i18n.t('search.filters.authorsPlural', { count: n, lng: lang });
        expect(word, `${lang} ${n}`).not.toContain('search.filters');
        expect(word.trim(), `${lang} ${n}`).not.toBe('');
      }
    }
  });

  it('clears with a named button and returns focus to the chip', () => {
    render(<Harness initial={['u-priya']} />);
    const clear = screen.getByRole('button', { name: 'Clear Author filter' });
    expect(clear.tagName).toBe('BUTTON');
    clear.focus();
    fireEvent.click(clear);
    expect(screen.queryByText('Priya Shah')).toBeNull();
    const trigger = screen.getByRole('button', { name: /Author/ });
    expect(document.activeElement).toBe(trigger);
  });
});

describe('FilterDropdown set chip keyboard', () => {
  it('a set chip opens from the keyboard: its trigger is a button named by its value', () => {
    render(<Harness initial={['u-priya']} />);
    const trigger = screen.getByRole('button', { name: 'Author is Priya Shah' });
    expect(trigger.tagName).toBe('BUTTON');
  });
});

describe('FilterDropdown options', () => {
  it('each option checkbox is named by its label, so it can be chosen from the keyboard', async () => {
    render(<Harness initial={[]} />);
    fireEvent.click(screen.getByRole('button', { name: 'Author' }));
    expect(await screen.findByRole('checkbox', { name: 'Priya Shah' })).toBeTruthy();
    expect(screen.getByRole('checkbox', { name: 'Arjun Rao' })).toBeTruthy();
  });
});
