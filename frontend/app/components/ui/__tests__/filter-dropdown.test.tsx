import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import enUS from '@/lib/i18n/locales/en-US.json';

vi.mock('react-i18next', () => {
  const lookup = (key: string): unknown =>
    key.split('.').reduce<unknown>((node, part) => (node as Record<string, unknown> | undefined)?.[part], enUS);
  const t = (key: string, opts?: Record<string, unknown>) => {
    const template = lookup(key) ?? opts?.defaultValue;
    if (typeof template !== 'string') return key;
    return template.replace(/\{\{(\w+)\}\}/g, (_m, name: string) => String(opts?.[name] ?? ''));
  };
  return {
    useTranslation: () => ({ t, i18n: { language: 'en-US' } }),
    initReactI18next: { type: '3rdParty', init: () => undefined },
  };
});

const { FilterDropdown } = await import('../filter-dropdown');

afterEach(() => cleanup());

const OPTIONS = [
  { value: 'pdf', label: 'PDF' },
  { value: 'email', label: 'Email' },
];

function renderWith(selected: string[], onSelectionChange = vi.fn()) {
  render(
    <Theme>
      <FilterDropdown
        label="Type"
        pluralLabel="Types"
        options={OPTIONS}
        selectedValues={selected}
        onSelectionChange={onSelectionChange}
      />
    </Theme>,
  );
  return onSelectionChange;
}

describe('FilterDropdown with values chosen (accessibility)', () => {
  it('the clear ✕ is a real button a keyboard reaches, named from i18n, and clears', () => {
    const onChange = renderWith(['pdf', 'email']);
    const clear = screen.getByRole('button', { name: 'Clear Type filter' });
    // A native button: focusable with Tab, and Enter or Space activate it.
    expect(clear.tagName).toBe('BUTTON');
    expect(clear.getAttribute('type')).toBe('button');
    clear.focus();
    expect(document.activeElement).toBe(clear);
    fireEvent.click(clear);
    expect(onChange).toHaveBeenCalledWith([]);
  });

  it('the chip that opens the list is a button with a name, so aria-haspopup and aria-expanded are allowed', () => {
    renderWith(['pdf', 'email']);
    const trigger = screen.getByRole('button', { name: /Type\s*is any of\s*2\s*Types/ });
    expect(trigger.tagName).toBe('BUTTON');
    expect(trigger.getAttribute('aria-haspopup')).toBe('dialog');
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
    trigger.focus();
    expect(document.activeElement).toBe(trigger);
    fireEvent.click(trigger);
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
  });

  it('one value chosen reads "is" and names the value, never "is any of 1"', () => {
    renderWith(['pdf']);
    expect(screen.getByRole('button', { name: /^Type\s*is\s*PDF$/ })).toBeTruthy();
    expect(screen.queryByText('is any of')).toBeNull();
  });
});

describe('FilterDropdown groups', () => {
  it('heads a run of grouped options once, with its note, and leaves ungrouped options unheaded', () => {
    render(
      <Theme>
        <FilterDropdown
          label="Author"
          options={[
            { value: 'a', label: 'Ana' },
            { value: 'b', label: 'Bo', group: 'Other members', groupNote: 'Nothing by them here.' },
            { value: 'c', label: 'Cy', group: 'Other members', groupNote: 'Nothing by them here.' },
          ]}
          selectedValues={[]}
          onSelectionChange={vi.fn()}
        />
      </Theme>,
    );
    fireEvent.click(screen.getByRole('button', { name: /Author/ }));
    expect(screen.getAllByText('Other members')).toHaveLength(1);
    expect(screen.getAllByText('Nothing by them here.')).toHaveLength(1);
    const [ana, head, bo] = ['Ana', 'Other members', 'Bo'].map((text) => screen.getByText(text));
    expect(ana!.compareDocumentPosition(head!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(head!.compareDocumentPosition(bo!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // A screen reader hears the heading and note with each grouped option, and nothing extra with the others.
    const described = (name: string) =>
      (screen.getByRole('checkbox', { name }).getAttribute('aria-describedby') ?? '')
        .split(' ').filter(Boolean).map((id) => document.getElementById(id)?.textContent);
    expect(described('Bo')).toEqual(['Other members', 'Nothing by them here.']);
    expect(described('Cy')).toEqual(['Other members', 'Nothing by them here.']);
    expect(described('Ana')).toEqual([]);
  });
});

describe('FilterDropdown server search: a search still waiting for its pause', () => {
  it('is cancelled when the picker closes, so it cannot answer the emptied field', () => {
    vi.useFakeTimers();
    try {
      const onSearch = vi.fn();
      render(
        <Theme>
          <FilterDropdown label="Author" options={OPTIONS} selectedValues={[]} onSelectionChange={vi.fn()} onSearch={onSearch} searchable />
        </Theme>,
      );
      const trigger = screen.getByRole('button', { name: /Author/ });
      fireEvent.click(trigger);
      fireEvent.change(screen.getByPlaceholderText('Search'), { target: { value: 'Pri' } });
      // Close and reopen before the 300 ms pause is over.
      fireEvent.click(trigger);
      fireEvent.click(trigger);
      act(() => void vi.advanceTimersByTime(1000));
      expect(onSearch.mock.calls.map((c) => c[0])).not.toContain('Pri');
      expect(onSearch).toHaveBeenCalledWith('');
    } finally {
      vi.useRealTimers();
    }
  });

  it('is cancelled when the dropdown goes away', () => {
    vi.useFakeTimers();
    try {
      const onSearch = vi.fn();
      const { unmount } = render(
        <Theme>
          <FilterDropdown label="Author" options={OPTIONS} selectedValues={[]} onSelectionChange={vi.fn()} onSearch={onSearch} searchable />
        </Theme>,
      );
      fireEvent.click(screen.getByRole('button', { name: /Author/ }));
      fireEvent.change(screen.getByPlaceholderText('Search'), { target: { value: 'Pri' } });
      unmount();
      act(() => void vi.advanceTimersByTime(1000));
      expect(onSearch).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it('a search that waited its pause still runs', () => {
    vi.useFakeTimers();
    try {
      const onSearch = vi.fn();
      render(
        <Theme>
          <FilterDropdown label="Author" options={OPTIONS} selectedValues={[]} onSelectionChange={vi.fn()} onSearch={onSearch} searchable />
        </Theme>,
      );
      fireEvent.click(screen.getByRole('button', { name: /Author/ }));
      fireEvent.change(screen.getByPlaceholderText('Search'), { target: { value: 'Pri' } });
      act(() => void vi.advanceTimersByTime(300));
      expect(onSearch).toHaveBeenCalledWith('Pri');
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('FilterDropdown options from the keyboard', () => {
  const open = (props: Partial<React.ComponentProps<typeof FilterDropdown>> = {}) => {
    const onChange = vi.fn();
    render(
      <Theme>
        <FilterDropdown label="Type" options={OPTIONS} selectedValues={[]} onSelectionChange={onChange} {...props} />
      </Theme>,
    );
    fireEvent.click(screen.getByRole('button', { name: /Type/ }));
    return onChange;
  };
  const press = (key: string) => fireEvent.keyDown(document.activeElement!, { key });

  it('arrow keys walk the named checkboxes, from the search field too, and Enter ticks one', () => {
    const onChange = open({ searchable: true });
    screen.getByRole('textbox').focus();
    press('Enter');
    expect(onChange).not.toHaveBeenCalled();
    press('ArrowDown');
    expect(document.activeElement).toBe(screen.getByRole('checkbox', { name: 'PDF' }));
    press('ArrowDown');
    press('ArrowDown');      // stays on the last one
    expect(document.activeElement).toBe(screen.getByRole('checkbox', { name: 'Email' }));
    press('Enter');
    expect(onChange).toHaveBeenCalledExactlyOnceWith(['email']);
    press('ArrowUp');
    expect(document.activeElement).toBe(screen.getByRole('checkbox', { name: 'PDF' }));
  });

  it('a row is as tall as its wrapped name, so it never runs over the next one', () => {
    open();
    expect(screen.getByRole('checkbox', { name: 'PDF' }).parentElement!.style.flexShrink).toBe('0');
  });
});
