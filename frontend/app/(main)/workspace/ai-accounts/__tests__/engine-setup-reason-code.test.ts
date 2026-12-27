/**
 * ENGINE-SETUP: a setup check's reasonCode (why, where the state alone does not say) reaches the page as the server
 * sent it; one this build does not know is dropped, so the row reads by its state alone.
 */
import { describe, expect, it } from 'vitest';
import { toCodingEngineView } from '../api';

const viewWith = (checks: unknown[]) =>
  toCodingEngineView({
    engines: [],
    orgDefault: null,
    choice: 'none',
    setup: { ready: false, readyEngines: [], checks },
  });

describe('ENGINE-SETUP: reasonCode on a setup check', () => {
  it('each known reason passes through with its check', () => {
    const view = viewWith([
      {
        id: 'engine_sandbox',
        state: 'action_needed',
        reasonCode: 'code_execution_off',
        fix: { kind: 'doc_link', value: 'https://example.test/g' },
      },
      {
        id: 'engine_runs',
        state: 'action_needed',
        reasonCode: 'needs_engine_sandbox',
      },
      {
        id: 'isolation',
        state: 'unknown',
        reasonCode: 'broker_unreachable',
        engines: [],
      },
      {
        id: 'images',
        state: 'action_needed',
        reasonCode: 'no_sandbox_broker',
        engines: [],
      },
    ]);
    expect(view.setup?.checks.map((c) => [c.id, c.reasonCode])).toEqual([
      ['engine_sandbox', 'code_execution_off'],
      ['engine_runs', 'needs_engine_sandbox'],
      ['isolation', 'broker_unreachable'],
      ['images', 'no_sandbox_broker'],
    ]);
  });

  it('an unknown or malformed reason is dropped and the check is kept', () => {
    const view = viewWith([
      { id: 'engine_sandbox', state: 'unknown', reasonCode: 'dns_failed' },
      { id: 'labs', state: 'ok', reasonCode: 42 },
      { id: 'models', state: 'ok' },
    ]);
    expect(view.setup?.checks).toEqual([
      { id: 'engine_sandbox', state: 'unknown' },
      { id: 'labs', state: 'ok' },
      { id: 'models', state: 'ok' },
    ]);
  });
});
