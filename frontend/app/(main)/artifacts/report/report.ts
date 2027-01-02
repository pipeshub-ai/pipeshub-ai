import type { TFunction } from 'i18next';
import type { TileState } from '@/app/(main)/dashboards/refresh';
import type { OnlyForMaker, TileDefinition, TileGroup, TileResult } from '@/app/(main)/dashboards/types';
import { appLocale } from '@/lib/utils/app-locale';

/** The kind of file a report of a dashboard is. Its content holds ids of people, so it is shown on its own page and by nothing else. */
export const REPORT_TYPE = 'DASHBOARD_SNAPSHOT';

export const isReport = (item: { artifactType: string }): boolean => item.artifactType === REPORT_TYPE;

export const reportHref = (id: string): string => `/artifacts/report/?artifactId=${encodeURIComponent(id)}`;

/** In a bar by person, `label` is null for somebody the reader is not shown; with `nameUnread` nobody could ask. */
type ReportGroup = TileGroup & { nameUnread?: boolean };

/** A tile as it was counted then, with what draws it beside it. */
export type ReportTile = Omit<TileResult, 'groups' | 'nextPageMark'> &
  Pick<TileDefinition, 'title' | 'width' | 'columns' | 'text' | 'group_by' | 'measure'> & { groups?: ReportGroup[] };

export interface DashboardReport {
  id: string;
  /** The reader made it. */
  own: boolean;
  title: string;
  layout: string;
  madeAt: number;
  timezone: string;
  onlyForMaker: OnlyForMaker[];
  namesUnread: boolean;
  tiles: ReportTile[];
}

/** Bars of two people without a name stay two bars: each is a person of its own, and which one is not said. */
function named(groups: ReportGroup[], t: TFunction): TileGroup[] {
  let hidden = 0;
  return groups.map(({ nameUnread, ...group }) => {
    if (group.label) return group;
    if (nameUnread) return { ...group, label: t('dashboards.report.nameUnread') };
    hidden += 1;
    if (hidden === 1) return { ...group, label: t('dashboards.report.aPerson') };
    return { ...group, label: hidden === 2 ? t('dashboards.report.anotherPerson') : t('dashboards.report.anotherPersonNth', { number: hidden }) };
  });
}

/** What the tiles of a live page are drawn from, out of a report. */
export function drawn(report: DashboardReport, t: TFunction): { tiles: TileDefinition[]; states: ReadonlyMap<string, TileState> } {
  const states = new Map<string, TileState>();
  const tiles = report.tiles.map((tile): TileDefinition => {
    const { title, width, columns, text, group_by, measure } = tile;
    const groups = tile.groups && group_by?.person_role ? named(tile.groups, t) : tile.groups;
    // Text that was set aside has no words of its own to show: its state says why.
    if (tile.type !== 'text' || tile.status !== 'ok') {
      states.set(tile.tile, {
        result: { ...tile, groups }, checkedAt: null, loading: false, failure: null, loadingMore: false, moreFailed: false,
      });
    }
    return { id: tile.tile, type: tile.type ?? undefined, title, width, columns, text, group_by, measure };
  });
  return { tiles, states };
}

/** The moment in the zone its days were counted in; UTC where this browser does not know that zone, and then it says so. */
export function madeWhen({ madeAt, timezone }: Pick<DashboardReport, 'madeAt' | 'timezone'>): { when: string; zone: string } {
  const at = (zone: string) => new Intl.DateTimeFormat(appLocale(), { dateStyle: 'long', timeStyle: 'short', timeZone: zone }).format(madeAt);
  try {
    return { when: at(timezone), zone: timezone };
  } catch {
    return { when: at('UTC'), zone: 'UTC' };
  }
}
