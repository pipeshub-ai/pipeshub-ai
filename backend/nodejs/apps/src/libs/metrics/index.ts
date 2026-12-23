import { getCapability } from '../plugins/capabilities';
import type {
  HistogramDefinition,
  MetricDefinition,
  MetricLabels,
  MetricsCapability,
} from '../plugins/capabilities';

/**
 * Operational metrics for application code, on whatever registry a plug-in provides (the `metrics` capability).
 *
 * Instruments are declared where the code that counts lives, usually at module load, before plug-ins load: each is
 * created on the provided registry at its first use. A build without such a plug-in counts nothing, and
 * `serialize()` answers an empty registry.
 */

type Counter = ReturnType<MetricsCapability['createCounter']>;
type Gauge = ReturnType<MetricsCapability['createGauge']>;
type Histogram = ReturnType<MetricsCapability['createHistogram']>;

// Every declared instrument, so serialize() can create the ones not used yet:
// a counter's zero series must be scraped before its first increment.
const declared: Array<() => unknown> = [];

function lazily<T>(
  create: (registry: MetricsCapability) => T,
): () => T | undefined {
  // One per registry: a registry provided later (a reloaded plug-in, a test's own) gets its own instrument.
  const made = new WeakMap<MetricsCapability, T>();
  return () => {
    const registry = getCapability('metrics');
    if (registry === undefined) return undefined;
    let instrument = made.get(registry);
    if (instrument === undefined) {
      instrument = create(registry);
      made.set(registry, instrument);
    }
    return instrument;
  };
}

export const opsMetrics = {
  createCounter(def: MetricDefinition): Counter {
    const real = lazily((r) => r.createCounter(def));
    declared.push(real);
    return {
      inc: (labels?: MetricLabels, value?: number) =>
        real()?.inc(labels, value),
    };
  },
  createGauge(def: MetricDefinition): Gauge {
    const real = lazily((r) => r.createGauge(def));
    declared.push(real);
    return {
      set: (labels: MetricLabels, value: number) => real()?.set(labels, value),
      reset: () => real()?.reset(),
    };
  },
  createHistogram(def: HistogramDefinition): Histogram {
    const real = lazily((r) => r.createHistogram(def));
    declared.push(real);
    return {
      observe: (labels: MetricLabels, value: number) =>
        real()?.observe(labels, value),
    };
  },
  /** The provided registry in the Prometheus text format; empty without one. */
  serialize(): Promise<string> {
    const registry = getCapability('metrics');
    if (registry === undefined) return Promise.resolve('');
    for (const create of declared) create();
    return registry.serialize();
  },
};

export type { HistogramDefinition, MetricDefinition, MetricLabels };
