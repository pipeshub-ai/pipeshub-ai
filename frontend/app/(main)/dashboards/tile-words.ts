import type { TFunction } from 'i18next';
import { fieldLabel, formatNumber } from './format';
import type { TileDefinition, TileDescription, TileResult } from './types';

export interface TileWords {
  /** The state in one line; null when the values speak for themselves. */
  headline: string | null;
  tone: 'good' | 'quiet' | 'warning';
  /** Whether the number, the chart or the rows may be shown. */
  shows: boolean;
  /** The values are a lower limit and must be marked as one wherever they stand. */
  atLeast: boolean;
  retry: boolean;
  notes: string[];
}

/**
 * Whether the server has said of every one of these tiles what it counts; a text counts nothing. Only then may they be saved,
 * from wherever that is done: without its sentence nobody can judge a tile.
 */
export function allDescribed(tiles: TileDefinition[], descriptions: TileDescription[]): boolean {
  const said = new Set(descriptions.filter((d) => d.sentence?.length).map((d) => d.tile));
  return tiles.every((tile) => tile.type === 'text' || said.has(tile.id));
}

/** Lines about records that were left out, for a tile whose counts may be shown. */
function leftOut(result: TileResult, tile: TileDefinition, t: TFunction): string[] {
  const notes: string[] = [];
  if (result.withoutNumber && tile.measure) {
    notes.push(t('dashboards.tile.withoutNumber', {
      field: fieldLabel(t, tile.measure.field), value: formatNumber(result.withoutNumber), total: formatNumber(result.total ?? result.withoutNumber),
    }));
  }
  if (result.undecided) notes.push(t('dashboards.tile.undecidedCount', { value: formatNumber(result.undecided) }));
  for (const [field, count] of Object.entries(result.lacking ?? {})) {
    notes.push(t('dashboards.tile.lacking', { field: fieldLabel(t, field), value: formatNumber(count) }));
  }
  for (const [field, count] of Object.entries(result.neverCarried ?? {})) {
    notes.push(t('dashboards.tile.neverCarried', { field: fieldLabel(t, field), value: formatNumber(count) }));
  }
  if (result.archivedNotCounted) notes.push(t('dashboards.tile.archived', { value: formatNumber(result.archivedNotCounted) }));
  return notes;
}

/** Why a tile cannot be counted here; a reason this page does not know is one of a newer version. */
export function unsupported(reason: string | null | undefined, t: TFunction): string {
  switch (reason) {
    case 'switched_off':
      return t('dashboards.tile.switchedOff');
    case 'people_not_allowed':
      return t('dashboards.tile.people');
    case 'store_cannot_answer':
      return t('dashboards.tile.store');
    case 'limited_to_folders':
      return t('dashboards.tile.folders');
    case 'collection_and_folder':
      return t('dashboards.tile.collectionAndFolder');
    case 'needs_repair':
      return t('dashboards.tile.needsRepair');
    default:
      return t('dashboards.tile.newer');
  }
}

/**
 * What a tile says about its own answer. Total over every state, also one this page does not know: a value is shown only
 * for a state that is known to carry one, and a 0 only when the server says that it is finished. `kept`: it is of a report,
 * where trying again or waiting changes nothing.
 */
export function tileWords(result: TileResult, tile: TileDefinition, t: TFunction, kept = false): TileWords {
  const said = (headline: string, over: Partial<TileWords> = {}): TileWords => ({
    headline, tone: 'quiet', shows: false, atLeast: false, retry: false, notes: [], ...over,
  });
  const { status, reason, value } = result;
  const total = result.total ?? value ?? 0;

  // With a reason it is a state of a newer server, which may mean that the value is not the whole one.
  if (status === 'ok' && !reason) {
    const notes = leftOut(result, tile, t);
    // Nobody looked at the records of a source that does not keep the field: finding nothing says nothing about them.
    const unasked = Object.entries(result.neverCarried ?? {});
    if (total === 0 && unasked.length > 0) {
      const [first, ...rest] = unasked.map(([field, count]) => t('dashboards.tile.neverCarried', { field: fieldLabel(t, field), value: formatNumber(count) }));
      return said(first, { notes: [...rest, ...notes.filter((note) => note !== first && !rest.includes(note))] });
    }
    if (total === 0) return said(t('dashboards.tile.nothing'), { tone: 'good', shows: value !== null && tile.type === 'number', notes });
    if (value === null) return said(t('dashboards.tile.noValues'), { notes: notes.length ? notes : [t('dashboards.tile.recordsCounted', { value: formatNumber(total) })] });
    return { headline: null, tone: 'quiet', shows: true, atLeast: false, retry: false, notes };
  }
  if (status === 'failed') {
    return said(kept && reason !== 'too_broad' ? t('dashboards.report.notCounted') : t('dashboards.tile.tooBroad'), { tone: 'warning' });
  }
  if (status !== 'partial') return said(unsupported(status === 'unsupported' ? reason : null, t));

  const found = result.lowerBound ? [t('dashboards.tile.foundSoFar', { value: formatNumber(result.lowerBound) })] : [];
  switch (reason) {
    // The same words whether it is hidden, gone or empty, and nothing beside them.
    case 'nothing_visible':
      return said(t('dashboards.tile.nothingVisible'));
    case 'no_account_matched':
      return said(t('dashboards.tile.noAccount'));
    case 'undecided':
      return said(t('dashboards.tile.undecided'), { tone: 'warning', notes: [...found, ...leftOut(result, tile, t)] });
    case 'at_least':
    case 'source_unsettled':
      if (value !== null && total > 0) {
        const atLeast = reason === 'at_least';
        const why = kept ? t('dashboards.report.partly') : atLeast ? t('dashboards.tile.narrow') : t('dashboards.tile.unsettled');
        return { headline: null, tone: 'warning', shows: true, atLeast, retry: false, notes: [why, ...leftOut(result, tile, t)] };
      }
      break;
    case 'unfinished':
      break;
    default:
      return said(t('dashboards.tile.newer'));
  }
  if (found.length > 0) return said(t('dashboards.tile.tooMany'), { tone: 'warning', notes: found });
  if (kept) return said(t('dashboards.report.notCounted'), { tone: 'warning' });
  return said(t('dashboards.tile.unfinished'), { tone: 'warning', retry: true });
}
