import { expect } from 'chai';
import { dropStoredEffortWhileOff } from '../../../src/modules/agent-harness/application/harness-schedule-runner';
import type { ScheduledRunAdmission } from '../../../src/modules/agent-harness/ports/schedules';

describe('a harness schedule firing with a stored reasoning effort', () => {
  const seen: unknown[] = [];
  const inner = {
    admit: async (r: { input: unknown }) => {
      seen.push(r.input);
      return { kind: 'admitted', runId: 'r', sessionId: 's' };
    },
  } as unknown as ScheduledRunAdmission;
  const request = (model: Record<string, unknown>) => ({ orgId: 'o', input: { query: 'q', model } }) as never;
  beforeEach(() => (seen.length = 0));

  it('keeps the effort while the choice is on', async () => {
    await dropStoredEffortWhileOff(inner, async () => true).admit(request({ modelKey: 'm', reasoningEffort: 'high' }));
    expect(seen[0]).to.deep.equal({ query: 'q', model: { modelKey: 'm', reasoningEffort: 'high' } });
  });

  it('drops the effort, and only it, once the choice is off', async () => {
    await dropStoredEffortWhileOff(inner, async () => false).admit(request({ modelKey: 'm', reasoningEffort: 'high' }));
    expect(seen[0]).to.deep.equal({ query: 'q', model: { modelKey: 'm' } });
  });

  it('does not read the switch when the schedule stored no effort', async () => {
    let asked = 0;
    await dropStoredEffortWhileOff(inner, async () => (asked++, false)).admit(request({ modelKey: 'm' }));
    expect(asked).to.equal(0);
    expect(seen[0]).to.deep.equal({ query: 'q', model: { modelKey: 'm' } });
  });
});
