'use client';

import { Button, Flex, Text } from '@radix-ui/themes';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { ChartTile, DataTable, type ChartPoint } from '@/app/components/charts';
import { SrLabel } from '@/app/components/data-display/page-skeletons';
import { safeRecordUrl } from '@/lib/utils/safe-record-url';
import { fieldLabel, formatCell, formatMonth, formatNumber, valueLabel } from '../format';
import type { TileState } from '../refresh';
import type { TileDefinition, TileResult } from '../types';

export interface TileBodyProps {
  definition: TileDefinition;
  result: TileResult;
  title: string;
  atLeast: boolean;
  asTable: boolean;
  timezone: string | undefined;
  state: Pick<TileState, 'loading' | 'loadingMore' | 'moreFailed'>;
  onShowMore: () => void;
  onPaper: boolean;
}

const counted = (t: TFunction, atLeast: boolean) => (value: number) =>
  atLeast ? t('dashboards.atLeastShort', { value: formatNumber(value) }) : formatNumber(value);

export function Note({ children }: { children: string }) {
  return <Text as="p" size="1" style={{ color: 'var(--text-secondary)', margin: 0 }}>{children}</Text>;
}

function NumberBody({ definition, result, title, atLeast, asTable }: TileBodyProps) {
  const { t } = useTranslation();
  const value = result.value ?? 0;
  if (asTable) {
    const measure = definition.measure;
    const format = counted(t, atLeast);
    const rows = [
      ...(measure ? [{ key: 'value', name: t(`dashboards.measures.${measure.op}`, { field: fieldLabel(t, measure.field) }), value: format(value) }] : []),
      { key: 'total', name: t('dashboards.chart.records'), value: format(result.total ?? value) },
    ];
    return (
      <DataTable
        name={title}
        columns={[{ key: 'name', label: t('dashboards.chart.measure') }, { key: 'value', label: t('dashboards.chart.value'), numeric: true }]}
        rows={rows.map((row) => ({ key: row.key, cells: { name: row.name, value: row.value } }))}
      />
    );
  }
  return (
    <Text as="p" size="8" weight="medium" data-testid="tile-figure" style={{ color: 'var(--text-primary)', margin: 0 }}>
      {atLeast ? t('dashboards.atLeast', { value: formatNumber(value) }) : formatNumber(value)}
    </Text>
  );
}

function BarBody({ definition, result, title, atLeast, asTable }: TileBodyProps) {
  const { t } = useTranslation();
  const field = definition.group_by?.field;
  const format = counted(t, atLeast);
  const points: ChartPoint[] = (result.groups ?? []).map((g) => ({
    key: g.key, count: g.count, label: valueLabel(t, field, g.label ?? '') || t('dashboards.tile.unnamed'),
  }));
  const largest = points.reduce<ChartPoint | null>((most, p) => (most && most.count >= p.count ? most : p), null);
  return (
    <>
      <ChartTile
        kind="bar"
        name={title}
        points={points}
        format={format}
        asTable={asTable}
        heads={{ point: field ? fieldLabel(t, field) : t('dashboards.chart.person'), count: t('dashboards.chart.records') }}
        // Bars found so far are neither all of them nor in order, and of very many groups the largest may be another.
        summary={atLeast || !largest ? `${title}. ${t('dashboards.tile.otherGroupsUnknown')}` : result.groupsCapped ? `${title}. ${t('dashboards.tile.groupsCapped')}` : t('dashboards.chart.barSummary', { title, label: largest.label, value: format(largest.count) })}
      />
      {result.otherGroups === undefined ? <Note>{t('dashboards.tile.otherGroupsUnknown')}</Note> : null}
      {result.otherGroups ? <Note>{t('dashboards.tile.otherGroups', { value: formatNumber(result.otherGroups) })}</Note> : null}
      {result.groupsCapped ? <Note>{t('dashboards.tile.groupsCapped')}</Note> : null}
      {result.ungrouped ? <Note>{t('dashboards.tile.ungrouped', { value: format(result.ungrouped) })}</Note> : null}
    </>
  );
}

function LineBody({ result, title, atLeast, asTable }: TileBodyProps) {
  const { t } = useTranslation();
  const format = counted(t, atLeast);
  const points: ChartPoint[] = (result.groups ?? []).map((g) => ({ key: g.key, label: formatMonth(g.key), count: g.count }));
  const highest = points.reduce<ChartPoint | null>((most, p) => (most && most.count >= p.count ? most : p), null);
  const last = points[points.length - 1];
  return (
    <>
      <ChartTile
        kind="line"
        name={title}
        points={points}
        format={format}
        asTable={asTable}
        heads={{ point: t('dashboards.chart.month'), count: t('dashboards.chart.records') }}
        // Of months counted so far, another may turn out to be the highest.
        summary={!highest || !last ? title : atLeast
          ? t('dashboards.chart.lineSummarySoFar', { title, from: points[0].label, to: last.label, value: format(last.count) })
          : t('dashboards.chart.lineSummary', { title, from: points[0].label, to: last.label, value: format(last.count), highest: format(highest.count), month: highest.label })}
      />
      {result.ungrouped ? <Note>{t('dashboards.tile.ungrouped', { value: format(result.ungrouped) })}</Note> : null}
      {result.olderRecords ? <Note>{t('dashboards.tile.older', { value: format(result.olderRecords) })}</Note> : null}
    </>
  );
}

function TableBody({ definition, result, title, atLeast, timezone, state, onShowMore, onPaper }: TileBodyProps) {
  const { t } = useTranslation();
  const rows = result.rows ?? [];
  const said = { shown: formatNumber(rows.length), total: counted(t, atLeast)(result.value ?? rows.length) };
  const isCut = atLeast || result.nextPageMark !== undefined || rows.length < (result.value ?? 0);
  const columns = definition.columns ?? ['title'];
  const nameOf = (row: (typeof rows)[number]) => {
    const name = <bdi>{row.title || t('dashboards.tile.unnamed')}</bdi>;
    // Into the product only.
    const url = safeRecordUrl(row.url);
    const href = url?.startsWith('/') ? url : undefined;
    return href ? (
      // A new tab: the record page loads whole, and the dashboard stays as it is.
      <a href={href} target="_blank" rel="noopener noreferrer" style={{ color: 'var(--text-primary)' }}>{name}</a>
    ) : name;
  };
  return (
    <>
      <DataTable
        name={title}
        columns={columns.map((key) => ({ key, label: fieldLabel(t, key), numeric: ['points', 'progress', 'resolution_days'].includes(key) }))}
        rows={rows.map((row) => ({
          key: row.id,
          cells: Object.fromEntries(columns.map((key) => {
            if (key === 'title') return [key, nameOf(row)];
            const cell = formatCell(t, key, row.cells?.[key], timezone);
            return [key, cell === null ? <span key={key} style={{ color: 'var(--text-secondary)' }}><span aria-hidden="true">–</span><SrLabel label={t('dashboards.tile.noValue')} /></span> : <bdi key={key}>{cell}</bdi>];
          })),
        }))}
      />
      <Flex align="center" gap="3" wrap="wrap">
        {/* Nothing can be pressed on paper for the rest, so it says that there is one. */}
        <Note>{onPaper && isCut ? t('dashboards.tile.rowsOnPaper', said) : t('dashboards.tile.rowsShown', said)}</Note>
        {atLeast ? <Note>{t('dashboards.tile.someRows')}</Note> : null}
        {state.moreFailed && !onPaper ? <Note>{t('dashboards.tile.moreFailed')}</Note> : null}
        {result.nextPageMark && !atLeast ? (
          <Button size="1" variant="soft" color="gray" loading={state.loadingMore} disabled={state.loading || state.loadingMore} onClick={onShowMore} className="touch-size">
            {t('dashboards.tile.showMore')}
          </Button>
        ) : null}
      </Flex>
    </>
  );
}

const BODIES = { number: NumberBody, bar: BarBody, line: LineBody, table: TableBody } as const;

export function TileBody(props: TileBodyProps) {
  const Body = BODIES[props.definition.type as keyof typeof BODIES];
  return Body ? <Body {...props} /> : null;
}
