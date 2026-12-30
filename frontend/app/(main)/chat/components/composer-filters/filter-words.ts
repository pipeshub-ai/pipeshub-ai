import type { TFunction } from 'i18next';
import type { ComposerDate, PersonChip } from '@/chat/stores/composer-filters-store';

/** A stored `YYYY-MM-DD` (a datetime reads as its day) as the reader's locale writes a day ("3 Dec 2026"). Read as a UTC day, as the server does. */
export function formatDay(iso: string, locale: string | undefined, withYear = true): string {
  const at = new Date(`${iso.slice(0, 10)}T00:00:00Z`);
  if (Number.isNaN(at.getTime())) return iso;
  try {
    return new Intl.DateTimeFormat(locale, { day: 'numeric', month: 'short', ...(withYear ? { year: 'numeric' } : {}), timeZone: 'UTC' }).format(at);
  } catch {
    return iso;
  }
}

/** How a date filter reads: on a day, before or after one, or between two. */
export function dateMode(d: ComposerDate): 'on' | 'before' | 'after' | 'between' {
  if (d.after && d.before) return d.after === d.before ? 'on' : 'between';
  return d.after ? 'after' : 'before';
}

export interface DateWords {
  /** "Date created" or "Last updated". */
  label: string;
  /** "on", "before" or "after"; none for a range, which reads as a phrase on its own. */
  op: string;
  /** "3 Dec 2026", or "1 Dec to 5 Dec 2026". */
  value: string;
  /** The whole phrase. */
  text: string;
}

export function dateWords(d: ComposerDate, t: TFunction, locale: string | undefined): DateWords {
  const mode = dateMode(d);
  const label = d.field === 'created' ? t('chat.composerFilters.dateCreated') : t('chat.composerFilters.dateModified');
  let value: string;
  if (mode === 'between') {
    const from = d.after as string;
    const to = d.before as string;
    // The year is said once when both days are in it.
    const sameYear = from.slice(0, 4) === to.slice(0, 4);
    value = t('chat.composerFilters.dateRange', { from: formatDay(from, locale, !sameYear), to: formatDay(to, locale) });
  } else {
    value = formatDay((d.after ?? d.before ?? '') as string, locale);
  }
  const op = mode === 'between' ? '' : t(`chat.composerFilters.dateOp_${mode}`);
  return { label, op, value, text: [label, op, value].filter(Boolean).join(' ') };
}

export function personName(p: { name: string; isCurrentUser?: boolean }, t: TFunction): string {
  const name = p.name || t('chat.composerFilters.unnamedPerson');
  return p.isCurrentUser ? t('chat.composerFilters.you', { name }) : name;
}

/** The first value and how many more: "Asha Rao", "Asha Rao and 2 more". */
export function andMore(first: string, total: number, t: TFunction): string {
  return total <= 1 ? first : t('chat.composerFilters.valueAndMore', { first, count: total - 1 });
}

export const peopleWords = (people: PersonChip[], t: TFunction): string | null =>
  people.length === 0 ? null : andMore(personName(people[0], t), people.length, t);
