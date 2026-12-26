import { describe, it, expect } from 'vitest';
import { lastRunLines, lastRunText } from '../last-run-summary';
import enUS from '@/lib/i18n/locales/en-US.json';
import testI18n from '@/lib/__tests__/test-i18n';

describe('lastRunLines', () => {
  it('lists why the run stopped first, then the counts that are not zero', () => {
    expect(
      lastRunLines({ pagesSaved: 40, failed: 0, robotsSkipped: 3, stopReason: 'max_pages', resumed: true }),
    ).toEqual([
      { key: 'stopReason.max_pages' },
      { key: 'resumed' },
      { key: 'pagesSaved', count: 40 },
      { key: 'robotsSkipped', count: 3 },
    ]);
  });

  it('shows nothing for a connector that reports no summary', () => {
    expect(lastRunLines(null)).toEqual([]);
    expect(lastRunLines({})).toEqual([]);
  });

  it('has a line for every reason a run stops, including a run whose start could not be saved or whose writes the graph was too busy for', () => {
    const lastRun = enUS.workspace.connectors.overview.lastRun as Record<string, unknown>;
    const reasons = ['max_pages', 'time_limit', 'stalled', 'rate_limited', 'start_not_recorded', 'graph_busy'] as const;
    for (const stopReason of reasons) {
      const [line] = lastRunLines({ stopReason });
      const [group, reason] = line.key.split('.');
      expect((lastRun[group] as Record<string, string>)[reason], line.key).toBeTruthy();
    }
  });

  it('adds the version dates still owed after the counts, with the days left when known', () => {
    const t = testI18n.t.bind(testI18n);
    const withEta = lastRunLines({ pagesSaved: 2, versionTimes: { pending: 1200, readsLastHour: 50, etaMs: 3 * 86_400_000 } });
    expect(withEta.map((line) => line.key)).toEqual(['pagesSaved', 'versionTimesEta']);
    expect(lastRunText(withEta[1], t)).toBe('Version dates: 1,200 pending, about 3 days left');

    const noEta = lastRunLines({ versionTimes: { pending: 1200, readsLastHour: 0, etaMs: null } });
    expect(noEta.map((line) => lastRunText(line, t))).toEqual(['Version dates: 1,200 pending']);

    // Less than a day still reads as one day, not zero.
    const [soon] = lastRunLines({ versionTimes: { pending: 5, readsLastHour: 50, etaMs: 0.2 * 86_400_000 } });
    expect(lastRunText(soon, t)).toBe('Version dates: 5 pending, about 1 day left');
  });

  it('adds no version dates line when none are owed or the connector does not report them', () => {
    expect(lastRunLines({ versionTimes: { pending: 0, readsLastHour: 9, etaMs: 0 } })).toEqual([]);
    expect(lastRunLines({ pagesSaved: 1 })).toEqual([{ key: 'pagesSaved', count: 1 }]);
  });

  it.each(['cs-CZ', 'de-DE', 'en-IN', 'en-US', 'es-ES', 'hi-IN', 'it-IT', 'ko-KR', 'zh-CN', 'zh-SG', 'zh-TW'])(
    '%s has the version dates lines',
    async (locale) => {
      const { default: messages } = await import(`@/lib/i18n/locales/${locale}.json`);
      const lastRun = messages.workspace.connectors.overview.lastRun as Record<string, string>;
      expect(lastRun.versionTimesPending).toContain('{{count');
      expect(lastRun.versionTimesEta).toContain('{{days');
    },
  );
});
