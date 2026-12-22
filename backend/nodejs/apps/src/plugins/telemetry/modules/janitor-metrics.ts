import { metricsBackend } from '../metrics-backend';

// Same names and labels as the Python services' (app/plugins/telemetry/modules/janitor_metrics.py). No per-org labels: the
// label set stays bounded however many organisations an install serves.
const runs = metricsBackend.createCounter({
  name: 'pipeshub_janitor_runs_total',
  help: 'Janitor task ticks, by how they ended',
  labelNames: ['task', 'outcome'],
});

const items = metricsBackend.createCounter({
  name: 'pipeshub_janitor_items_total',
  help: 'Items a janitor task handled, by result; deleted counts would-deletes in dry-run',
  labelNames: ['task', 'result', 'dry_run'],
});

const batchSeconds = metricsBackend.createHistogram({
  name: 'pipeshub_janitor_batch_seconds',
  help: 'Wall-clock time of one janitor batch',
  labelNames: ['task'],
  buckets: [0.05, 0.25, 1, 5, 15, 60, 300],
});

const backlog = metricsBackend.createGauge({
  name: 'pipeshub_janitor_backlog',
  help: 'Items a janitor task reported still waiting',
  labelNames: ['task'],
});

export const janitorMetrics = {
  run(task: string, outcome: string): void {
    runs.inc({ task, outcome });
  },
  items(task: string, result: string, n: number, dryRun: boolean): void {
    if (n > 0) items.inc({ task, result, dry_run: String(dryRun) }, n);
  },
  batch(task: string, seconds: number): void {
    batchSeconds.observe({ task }, seconds);
  },
  backlog(task: string, n: number): void {
    backlog.set({ task }, n);
  },
};
