/**
 * TS-UIS-02 (formatSourceDate), TS-UIS-03 (RecordProvenance leaves out what the source does not give, never says
 * "Unknown", keeps the sync time in a tooltip) and TS-A11Y-03 (the line's text holds 4.5:1 in both themes).
 */
import React from 'react';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, it, expect, afterEach, beforeAll, vi } from 'vitest';
import { render, screen, cleanup, fireEvent, act } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { i18n } from '@/lib/i18n';
import { formatSourceDate, RecordProvenance, type ProvenanceFields } from '../record-provenance';

vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));

const DAY = 86_400_000;
const NOW = Date.UTC(2026, 10, 20, 12);
const PRIYA = { id: 'u-priya', name: 'Priya Shah', isCurrentUser: false };
const ARJUN = { id: 'u-arjun', name: 'Arjun Rao', isCurrentUser: false };

beforeAll(async () => {
  // Radix's tooltip measures its trigger; jsdom has no ResizeObserver.
  globalThis.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
  await i18n.changeLanguage('en-US');
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('formatSourceDate', () => {
  it('is relative under 31 days', () => {
    expect(formatSourceDate(NOW, 'en-US', NOW)).toBe('today');
    expect(formatSourceDate(NOW - DAY, 'en-US', NOW)).toBe('yesterday');
    expect(formatSourceDate(NOW - 3 * DAY, 'en-US', NOW)).toBe('3 days ago');
    expect(formatSourceDate(NOW - 30 * DAY, 'en-US', NOW)).toBe('30 days ago');
  });

  it('is d MMM yyyy in the locale from 31 days on', () => {
    const ms = NOW - 31 * DAY;
    expect(formatSourceDate(ms, 'en-US', NOW)).toBe(new Intl.DateTimeFormat('en-US', { day: 'numeric', month: 'short', year: 'numeric' }).format(ms));
    expect(formatSourceDate(Date.UTC(2025, 2, 12, 12), 'en-GB', NOW)).toBe('12 Mar 2025');
    expect(formatSourceDate(Date.UTC(2025, 2, 12, 12), 'de-DE', NOW)).toBe('12. März 2025');
  });

  it('writes a future date out and has nothing for a missing one', () => {
    expect(formatSourceDate(NOW + 2 * DAY, 'en-GB', NOW)).toBe('22 Nov 2026');
    expect(formatSourceDate(null, 'en-US', NOW)).toBeNull();
    expect(formatSourceDate(undefined, 'en-US', NOW)).toBeNull();
    expect(formatSourceDate(Number.NaN, 'en-US', NOW)).toBeNull();
  });
});

function renderLine(metadata: Partial<ProvenanceFields>, props: Partial<React.ComponentProps<typeof RecordProvenance>> = {}) {
  return render(
    <Theme>
      <RecordProvenance metadata={metadata as ProvenanceFields} sourceLabel="SharePoint" {...props} />
    </Theme>,
  );
}

const FULL: ProvenanceFields = {
  location: ['Sales', 'Pricing'],
  sourceCreatedAtTimestamp: NOW - 40 * DAY,
  sourceLastModifiedTimestamp: NOW - 2 * DAY,
  author: PRIYA,
  lastModifiedBy: ARJUN,
  updatedAt: new Date(NOW - 3 * 3600_000).toISOString(),
};

async function tooltipOf(trigger: HTMLElement): Promise<string> {
  await act(async () => {
    fireEvent.focus(trigger);
  });
  const tip = await screen.findByRole('tooltip');
  return tip.textContent ?? '';
}

describe('RecordProvenance', () => {
  it('shows every fact the source gives', () => {
    vi.useFakeTimers({ now: NOW, toFake: ['Date'] });
    const { container } = renderLine(FULL);
    const text = container.textContent ?? '';
    expect(text).toContain('SharePoint');
    expect(text).toContain('Sales › Pricing');
    expect(text).toContain('Author');
    expect(text).toContain('Priya Shah');
    expect(text).toContain('Created ');
    expect(text).toContain('Last modified 2 days ago');
    expect(text).toContain('Arjun Rao');
  });

  it('omits each missing fact', () => {
    vi.useFakeTimers({ now: NOW, toFake: ['Date'] });
    const cases: Array<[keyof ProvenanceFields, string]> = [
      ['author', 'Priya Shah'],
      ['lastModifiedBy', 'Arjun Rao'],
      ['sourceCreatedAtTimestamp', 'Created'],
      ['sourceLastModifiedTimestamp', 'Last modified 2 days ago'],
      ['location', 'Pricing'],
    ];
    for (const [field, gone] of cases) {
      const { container } = renderLine({ ...FULL, [field]: null });
      const text = container.textContent ?? '';
      expect(text, field).not.toContain(gone);
      // Every other fact stays.
      for (const [other, kept] of cases) if (other !== field && !(field === 'sourceLastModifiedTimestamp' && other === 'lastModifiedBy')) expect(text, `${field} keeps ${other}`).toContain(kept);
      cleanup();
    }
    // A last modifier with no date still says who changed it.
    const { container } = renderLine({ ...FULL, sourceLastModifiedTimestamp: null });
    expect(container.textContent).toContain('Last modified by');
    expect(container.textContent).toContain('Arjun Rao');
  });

  it('never renders Unknown', () => {
    const { container } = renderLine({ location: null, author: null, lastModifiedBy: null, sourceCreatedAtTimestamp: null, sourceLastModifiedTimestamp: null });
    const text = container.textContent ?? '';
    expect(text).toBe('SharePoint');
    for (const word of ['Unknown', 'N/A', 'unknown', 'Synced']) expect(text).not.toContain(word);
  });

  it('sync time only in tooltip', async () => {
    vi.useFakeTimers({ now: NOW, toFake: ['Date'] });
    const { container } = renderLine(FULL);
    expect(container.textContent).not.toContain('Synced');
    expect(container.textContent).not.toContain('3 hours ago');
    const modified = container.querySelector('[data-provenance-modified]') as HTMLElement;
    const tip = await tooltipOf(modified);
    expect(tip).toContain('Modified in SharePoint on November 18, 2026.');
    expect(tip).toContain('Synced to PipesHub 3 hours ago.');
  });

  it('with no source dates, the sync time goes into the place tooltip, never the line', async () => {
    vi.useFakeTimers({ now: NOW, toFake: ['Date'] });
    const { container } = renderLine({ ...FULL, sourceCreatedAtTimestamp: null, sourceLastModifiedTimestamp: null });
    expect(container.textContent).not.toContain('Synced');
    expect(container.textContent).not.toMatch(/Last modified (?!by)/);
    const place = container.querySelector('[data-provenance-place]') as HTMLElement;
    expect(await tooltipOf(place)).toBe('SharePoint › Sales › Pricing. Synced to PipesHub 3 hours ago.');
  });

  it('a name is a button with an accessible name that adds that person', () => {
    const onPickAuthor = vi.fn();
    const onPickModifier = vi.fn();
    renderLine(FULL, { onPickAuthor, onPickModifier });
    fireEvent.click(screen.getByRole('button', { name: 'Show only items by Priya Shah' }));
    expect(onPickAuthor).toHaveBeenCalledWith(PRIYA);
    fireEvent.click(screen.getByRole('button', { name: 'Show only items Arjun Rao last changed' }));
    expect(onPickModifier).toHaveBeenCalledWith(ARJUN);
  });

  it('a name button keeps a visible keyboard focus: it is a Radix link button, never a style reset without a ring', () => {
    const { container } = renderLine(FULL, { onPickAuthor: vi.fn(), onPickModifier: vi.fn() });
    const buttons = [...container.querySelectorAll<HTMLButtonElement>('button[data-person-filter]')];
    expect(buttons).toHaveLength(2);
    for (const b of buttons) {
      // .rt-Link carries the theme's :focus-visible outline (focus-8).
      expect(b.classList.contains('rt-Link')).toBe(true);
      expect(b.style.all).toBe('');
      expect(b.style.outline).toBe('');
      b.focus();
      expect(document.activeElement).toBe(b);
    }
  });

  it('a name button shows only the name, so its visible label is inside its accessible name (WCAG 2.5.3)', () => {
    const { container } = renderLine(FULL, { onPickAuthor: vi.fn(), onPickModifier: vi.fn() });
    const buttons = [...container.querySelectorAll('button[data-person-filter]')];
    expect(buttons).toHaveLength(2);
    for (const b of buttons) {
      const visible = (b.textContent ?? '').trim();
      expect([PRIYA.name, ARJUN.name]).toContain(visible);
      expect(b.getAttribute('aria-label')).toContain(visible);
    }
  });
});

describe('RecordProvenance place line', () => {
  // The trail starts at the record's app, which the card already names: the source shows once, then the folders.
  it('names the source once when the trail starts with it', () => {
    const { container } = renderLine({ location: ['SharePoint', 'Sales', 'Pricing'] });
    const place = container.querySelector('[data-provenance-place]') as HTMLElement;
    const texts = [...place.querySelectorAll('.rt-Text')].map((el) => el.textContent);
    expect(texts).toEqual(['SharePoint', 'Sales › Pricing']);
    expect(place.getAttribute('aria-label')).toBe('SharePoint › Sales › Pricing');
  });

  it('matches the source name whatever its case or spacing', () => {
    const { container } = renderLine({ location: [' sharepoint ', 'Sales'] }, { sourceLabel: 'SharePoint' });
    expect((container.querySelector('[data-provenance-place]') as HTMLElement).getAttribute('aria-label')).toBe(
      'SharePoint › Sales',
    );
  });

  it('keeps a first segment that is not the source', () => {
    const { container } = renderLine({ location: ['Team site', 'Sales'] });
    expect((container.querySelector('[data-provenance-place]') as HTMLElement).getAttribute('aria-label')).toBe(
      'SharePoint › Team site › Sales',
    );
  });

  it('shows no chevron when the trail is only the source', () => {
    const { container } = renderLine({ location: ['SharePoint'] });
    const place = container.querySelector('[data-provenance-place]') as HTMLElement;
    expect(place.textContent).toBe('SharePoint');
    expect(place.querySelector('.material-icons-outlined')).toBeNull();
  });

  // A long source name must shrink and end in an ellipsis inside the card, leaving room for the trail; the full
  // place is in the tooltip and the accessible name.
  it('the source and the trail both truncate, and neither refuses to shrink', () => {
    const { container } = renderLine({ location: ['Sales', 'Pricing'] }, { sourceLabel: 'A very long connector name '.repeat(6) });
    const place = container.querySelector('[data-provenance-place]') as HTMLElement;
    expect(['0', '0px']).toContain(place.style.minWidth);
    const texts = [...place.querySelectorAll<HTMLElement>('.rt-Text')];
    expect(texts).toHaveLength(2);
    for (const el of texts) {
      expect(el.classList.contains('rt-truncate')).toBe(true);
      expect(el.style.flexShrink).not.toBe('0');
      expect(['0', '0px']).toContain(el.style.minWidth);
    }
  });
});

// TS-A11Y-03: the line is written in neutral 11 on the card's olive 2. Measured from the theme's own values.
const FRONTEND = path.resolve(__dirname, '../../../../../..');
const RADIX = readFileSync(path.join(FRONTEND, 'node_modules/@radix-ui/themes/styles.css'), 'utf8');
type Rgb = [number, number, number];
const decl = (name: string) => [...RADIX.matchAll(new RegExp(`--${name}: (#[0-9a-f]{6});`, 'g'))].map((m) => m[1]);
const rgb = (hex: string): Rgb => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16)) as Rgb;
const lin = (c: number) => (c / 255 <= 0.04045 ? c / 255 / 12.92 : ((c / 255 + 0.055) / 1.055) ** 2.4);
const lum = (v: Rgb) => 0.2126 * lin(v[0]) + 0.7152 * lin(v[1]) + 0.0722 * lin(v[2]);
const contrast = (a: Rgb, b: Rgb) => {
  const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
};

describe('provenance contrast', () => {
  it('the line uses neutral 11 text, which holds 4.5:1 on the card in light and dark', () => {
    const { container } = renderLine(FULL);
    const colours = new Set(
      [...container.querySelectorAll('[data-record-provenance] .rt-Text')]
        // The mark is decorative (aria-hidden) and drawn in the accent, not part of the line's text.
        .filter((el) => !el.closest('[aria-hidden="true"]'))
        .map((el) => (el as HTMLElement).style.color),
    );
    // Names are primary text, everything else secondary: nothing lighter.
    expect([...colours].sort()).toEqual(['var(--text-primary)', 'var(--text-secondary)']);
    // The theme's gray is olive.
    const [text11Light, text11Dark] = decl('olive-11');
    const [card2Light, card2Dark] = decl('olive-2');
    const light = contrast(rgb(text11Light), rgb(card2Light));
    const dark = contrast(rgb(text11Dark), rgb(card2Dark));
    expect(light).toBeGreaterThanOrEqual(4.5);
    expect(dark).toBeGreaterThanOrEqual(4.5);
  });
});
