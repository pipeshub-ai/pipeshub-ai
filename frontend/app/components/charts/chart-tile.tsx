'use client';

import { BarChart } from './bar-chart';
import { DataTable } from './data-table';
import { LineChart } from './line-chart';
import type { ChartProps } from './types';

const CHARTS = { bar: BarChart, line: LineChart } as const;

export interface ChartTileProps extends ChartProps {
  kind: keyof typeof CHARTS;
  name: string;
  /** What the points are and what was counted: the heads of the table view. */
  heads: { point: string; count: string };
  asTable: boolean;
}

/** A chart, or the same numbers as a table. */
export function ChartTile({ kind, name, heads, asTable, ...chart }: ChartTileProps) {
  if (!asTable) {
    const Chart = CHARTS[kind];
    return <Chart {...chart} />;
  }
  return (
    <DataTable
      name={name}
      columns={[{ key: 'point', label: heads.point }, { key: 'count', label: heads.count, numeric: true }]}
      rows={chart.points.map((p) => ({ key: p.key, cells: { point: <bdi>{p.label}</bdi>, count: chart.format(p.count) } }))}
    />
  );
}
