import type { JanitorTask } from './types';

/** Deletes nothing: its saved state shows the Node janitor is running, and under which lease. */
export const nodeHeartbeatTask: JanitorTask = {
  name: 'nodeHeartbeat',
  intervalMs: 3600_000,
  leased: true,
  defaultEnabled: true,
  defaultDryRun: false,
  settingKeys: [],
  available: () => true,
  runBatch(ctx) {
    const beats = Number(ctx.cursor.beats ?? 0) + 1;
    return Promise.resolve({
      processed: 1,
      deleted: 0,
      skipped: 0,
      failed: 0,
      more: false,
      cursor: { beats, lastBeatAt: ctx.now.getTime() },
    });
  },
};
