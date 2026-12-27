import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import enUS from '@/lib/i18n/locales/en-US.json';
import deDE from '@/lib/i18n/locales/de-DE.json';

const lang = vi.hoisted(() => ({ current: 'en-US' }));
// The real words of the language the test sets, so the tests read what a person sees.
vi.mock('react-i18next', () => ({
  useTranslation: () => {
    const words = (lang.current === 'de-DE' ? deDE : enUS) as unknown as Record<string, unknown>;
    const t = (key: string) => {
      const found = key.split('.').reduce<unknown>((node, part) => (node as Record<string, unknown> | undefined)?.[part], words);
      return typeof found === 'string' ? found : key;
    };
    return { t, i18n: { language: lang.current } };
  },
  initReactI18next: { type: '3rdParty', init: () => undefined },
}));

const { DateRangePicker, monthOfDay } = await import('../date-range-picker');
import type { DateFilterType } from '../date-range-picker';

type Props = React.ComponentProps<typeof DateRangePicker>;
const day = (iso: string) => screen.getByRole('button', { name: iso });
const tab = (name: string) => screen.getByRole('tab', { name });
const pickTab = (name: string) => {
  fireEvent.mouseDown(tab(name), { button: 0 });
  fireEvent.click(tab(name));
};

beforeEach(() => void vi.useFakeTimers({ toFake: ['Date'], now: new Date('2026-12-18T12:00:00Z') }));
afterEach(() => {
  lang.current = 'en-US';
  cleanup();
  vi.useRealTimers();
});

/** A parent that owns the value, as the composer does. */
function Controlled(props: Partial<Props> & { onChange?: (v: unknown) => void }) {
  const [v, setV] = React.useState<{ s?: string; e?: string; t?: DateFilterType }>({ s: props.startDate, e: props.endDate, t: props.dateType });
  return (
    <Theme>
      <button type="button" onClick={() => setV({})}>clear from outside</button>
      <DateRangePicker
        label="Date"
        inline
        startDate={v.s}
        endDate={v.e}
        dateType={v.t}
        maxDate="2026-12-18"
        onClear={() => setV({})}
        onApply={(s, e, t) => {
          props.onChange?.({ s, e, t });
          // As the composer maps it: before keeps only the end.
          setV(t === 'before' ? { e: s, t } : t === 'on' ? { s, e: s, t } : { s, e, t });
        }}
      />
    </Theme>
  );
}

describe('DateRangePicker inline', () => {
  it('draws the tabs and the calendar in place: no trigger, no popover, no Apply, no date box', () => {
    render(<Controlled />);
    expect(screen.getByTestId('date-range-inline')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Apply' })).toBeNull();
    expect(screen.queryByText('Start Date - End Date')).toBeNull();
    expect(document.querySelector('[data-radix-popper-content-wrapper]')).toBeNull();
    expect(screen.getAllByRole('tab')).toHaveLength(4);
  });

  it.each([
    ['On', ['2026-12-10'], [{ s: '2026-12-10', e: undefined, t: 'on' }]],
    ['Before', ['2026-12-10'], [{ s: '2026-12-10', e: undefined, t: 'before' }]],
    ['After', ['2026-12-10'], [{ s: '2026-12-10', e: undefined, t: 'after' }]],
    ['Between', ['2026-12-03', '2026-12-09'], [{ s: '2026-12-03', e: '2026-12-09', t: 'between' }]],
  ])('%s applies once, when complete', (mode, days, calls) => {
    const onChange = vi.fn();
    render(<Controlled onChange={onChange} />);
    pickTab(mode);
    days.forEach((d, i) => {
      if (i === days.length - 1) expect(onChange).not.toHaveBeenCalled();
      fireEvent.click(day(d));
    });
    expect(onChange.mock.calls.map((c) => c[0])).toEqual(calls);
  });

  it('a day after maxDate is disabled and does nothing', () => {
    const onChange = vi.fn();
    render(<Controlled onChange={onChange} />);
    pickTab('On');
    fireEvent.click(day('2026-12-19'));
    fireEvent.keyDown(day('2026-12-19'), { key: 'Enter' });
    expect(onChange).not.toHaveBeenCalled();
    expect(day('2026-12-19').getAttribute('aria-disabled')).toBe('true');
  });

  it('follows the parent: a value set from outside is shown, and clearing from outside empties the calendar', () => {
    render(<Controlled startDate="2026-12-02" endDate="2026-12-04" dateType="between" />);
    expect(day('2026-12-02').getAttribute('aria-pressed')).toBe('true');
    expect(day('2026-12-04').getAttribute('aria-pressed')).toBe('true');
    fireEvent.click(screen.getByRole('button', { name: 'clear from outside' }));
    expect(day('2026-12-02').getAttribute('aria-pressed')).toBe('false');
    expect(day('2026-12-04').getAttribute('aria-pressed')).toBe('false');
  });

  it('shows the month of a date set from outside, not only its selection', () => {
    function Outside() {
      const [range, setRange] = React.useState({ s: '2026-12-02', e: '2026-12-04' });
      return (
        <Theme>
          <button type="button" onClick={() => setRange({ s: '2026-11-10', e: '2026-11-12' })}>move to November</button>
          <DateRangePicker label="Date" inline startDate={range.s} endDate={range.e} dateType="between" maxDate="2026-12-18" onApply={() => undefined} />
        </Theme>
      );
    }
    render(<Outside />);
    expect(day('2026-12-02').getAttribute('aria-pressed')).toBe('true');
    fireEvent.click(screen.getByRole('button', { name: 'move to November' }));
    expect(day('2026-11-10').getAttribute('aria-pressed')).toBe('true');
    expect(day('2026-11-12').getAttribute('aria-pressed')).toBe('true');
  });

  it('opens on the month a day names, whatever the zone: 1 December is in December', () => {
    expect(monthOfDay('2026-12-01')).toEqual({ month: 11, year: 2026 });
    expect(monthOfDay('2026-01-31')).toEqual({ month: 0, year: 2026 });
    const zone = process.env.TZ;
    process.env.TZ = 'America/Los_Angeles';
    try {
      render(<Controlled startDate="2026-12-01" endDate="2026-12-01" dateType="on" />);
      expect(day('2026-12-01').getAttribute('aria-pressed')).toBe('true');
    } finally {
      if (zone === undefined) delete process.env.TZ;
      else process.env.TZ = zone;
    }
  });

  it('a Before value (only an end) shows that day selected', () => {
    render(<Controlled endDate="2026-12-06" dateType="before" />);
    expect(day('2026-12-06').getAttribute('aria-pressed')).toBe('true');
  });

  it('a half-made Between survives a parent re-render, and does not apply', () => {
    const onChange = vi.fn();
    const { rerender } = render(<Controlled onChange={onChange} />);
    fireEvent.click(day('2026-12-03'));
    rerender(<Controlled onChange={onChange} />);
    fireEvent.click(day('2026-12-08'));
    expect(onChange).toHaveBeenCalledTimes(1);
    expect(onChange.mock.calls[0][0]).toEqual({ s: '2026-12-03', e: '2026-12-08', t: 'between' });
  });

  it('days are buttons for the keyboard: Enter and Space pick, other keys do not', () => {
    const onChange = vi.fn();
    render(<Controlled onChange={onChange} />);
    pickTab('On');
    fireEvent.keyDown(day('2026-12-05'), { key: 'a' });
    expect(onChange).not.toHaveBeenCalled();
    fireEvent.keyDown(day('2026-12-05'), { key: ' ' });
    expect(onChange).toHaveBeenCalledTimes(1);
  });
});

describe('DateRangePicker as a popover (unchanged)', () => {
  it('a set date is a button the keyboard reaches, beside its clear button', () => {
    render(
      <Theme>
        <DateRangePicker label="Date" startDate="2026-12-10" endDate="2026-12-10" dateType="on" onApply={() => {}} onClear={() => {}} />
      </Theme>,
    );
    const chip = screen.getByRole('button', { name: /^Date/ });
    expect(chip.tagName).toBe('BUTTON');
    expect(chip.getAttribute('aria-haspopup')).toBe('dialog');
    expect(chip.contains(screen.getByRole('button', { name: 'Clear date' }))).toBe(false);
  });

  it('still waits for Apply', () => {
    const onApply = vi.fn();
    render(
      <Theme>
        <DateRangePicker label="Created" onApply={onApply} onClear={() => undefined} defaultDateType="on" />
      </Theme>,
    );
    fireEvent.click(screen.getByRole('button', { name: /Created/ }));
    fireEvent.click(screen.getByText('15'));
    expect(onApply).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Apply' }));
    expect(onApply).toHaveBeenCalledTimes(1);
  });

  it('keeps its tab order On, Between, Before, After', () => {
    render(
      <Theme>
        <DateRangePicker label="Created" onApply={() => undefined} onClear={() => undefined} />
      </Theme>,
    );
    fireEvent.click(screen.getByRole('button', { name: /Created/ }));
    expect(screen.getAllByRole('tab').map((x) => (x.textContent as string).slice(0, (x.textContent as string).length / 2))).toEqual(['On', 'Between', 'Before', 'After']);
  });
});


describe('the calendar speaks the app\'s language', () => {
  const open = () => {
    render(<Theme><DateRangePicker label="Datum" inline defaultDateType="on" startDate="2026-12-10" onApply={() => undefined} onClear={() => undefined} /></Theme>);
  };

  it('English keeps its mode tabs, month and two-letter weekdays', () => {
    open();
    expect(['On', 'Before', 'After', 'Between'].every((n) => screen.queryByRole('tab', { name: n }))).toBe(true);
    expect(screen.getByText('December 2026')).toBeTruthy();
    expect(screen.getByText('Su')).toBeTruthy();
    expect(screen.getByText('Sa')).toBeTruthy();
  });

  it('German shows German mode tabs, month and weekday names', () => {
    lang.current = 'de-DE';
    open();
    expect(['Am', 'Vor', 'Nach', 'Zwischen'].every((n) => screen.queryByRole('tab', { name: n }))).toBe(true);
    expect(screen.queryByRole('tab', { name: 'Between' })).toBeNull();
    expect(screen.getByText('Dezember 2026')).toBeTruthy();
    expect(['So', 'Mo', 'Di', 'Mi', 'Do', 'Fr', 'Sa'].every((d) => screen.queryAllByText(d).length > 0)).toBe(true);
    expect(screen.queryByText('December 2026')).toBeNull();
  });

  it('the tab list never scrolls: it clips the 2px its underline overlaps, and a long label ellipsizes', () => {
    lang.current = 'de-DE';
    open();
    const list = screen.getAllByRole('tab')[0].parentElement as HTMLElement;
    expect(list.style.overflow).toBe('hidden');
    for (const t of screen.getAllByRole('tab')) {
      expect(t.style.minWidth).toBe('0');
      expect(t.style.textOverflow).toBe('ellipsis');
    }
  });
});
