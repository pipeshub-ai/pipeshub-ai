import { describe, expect, it } from 'vitest';
import { statsInFlight } from '../fetch-instance-stats';
import type { ConnectorStatsResponse } from '../../types';

type Stats = ConnectorStatsResponse['data']['stats'];
const stats = (indexingStatus: Record<string, number>, extra: Partial<Stats> = {}): Stats =>
  ({ total: 0, indexingStatus, ...extra }) as unknown as Stats;

describe('statsInFlight', () => {
  it('keeps the panel reading while any record still to index is left', () => {
    expect(statsInFlight(stats({ QUEUED: 1 }))).toBe(true);
    expect(statsInFlight(stats({ IN_PROGRESS: 1 }))).toBe(true);
    // Stored this way until the event is acknowledged; the Overview counts it as "Not indexed", but it still gets indexed.
    expect(statsInFlight(stats({ NOT_STARTED: 100 }))).toBe(true);
    expect(statsInFlight(stats({ PAUSED: 3 }))).toBe(true);
  });

  it('keeps reading while AI enrichment is queued', () => {
    expect(statsInFlight(stats({ COMPLETED: 5 }, { extractionStatus: { QUEUED: 2 } as unknown as Stats['extractionStatus'] }))).toBe(true);
  });

  it('stops once nothing is moving, or before any counts were read', () => {
    expect(statsInFlight(stats({ COMPLETED: 5, FAILED: 2, EMPTY: 1 }))).toBe(false);
    expect(statsInFlight(undefined)).toBe(false);
  });
});
