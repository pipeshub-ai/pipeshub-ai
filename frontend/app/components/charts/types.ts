export interface ChartPoint {
  key: string;
  label: string;
  count: number;
}

export interface ChartProps {
  points: ChartPoint[];
  /** One sentence that says what the chart shows: its accessible name. */
  summary: string;
  /** Writes a count, with whatever the reader must know about it ("at least"). */
  format: (count: number) => string;
}
