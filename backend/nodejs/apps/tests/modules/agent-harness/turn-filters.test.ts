/**
 * A chat turn's people on the durable path. The durable route carries them in the run input's `filters`, the
 * run requires `turn_filters` of the worker that claims it (never guarded: an older worker would search without
 * them), a child run inherits them, and the run input's `appliedFilters` is held to the chat routes' shape and
 * limits.
 */
import { expect } from 'chai';
import { childInput } from '../../../src/modules/agent-harness/application/child-run-service';
import type { HarnessRun, RunInputSnapshot } from '../../../src/modules/agent-harness/domain/execution';
import {
  carriesTurnFilters,
  TURN_FILTERS_FEATURE,
} from '../../../src/modules/agent-harness/domain/turn-filters';
import { admissionRequirements, GUARDED_WORKER_FEATURES } from '../../../src/modules/agent-harness/domain/worker-compat';
import { workerInput } from '../../../src/modules/agent-harness/domain/worker-input';
import { chatTurnInput } from '../../../src/modules/agent-harness/transport/chat-turn-route';
import { admissionBodySchema, runInputSchema } from '../../../src/modules/agent-harness/transport/schemas';
import { goldenSpecSubject } from './support/golden-run-spec';

const PEOPLE = [{ roles: ['author'], self: true }];
const BASE: RunInputSnapshot = goldenSpecSubject().run.input!;

describe('Turn filters on the durable path', () => {
  it('a turn with people is a durable turn carrying them', () => {
    const input = chatTurnInput({ query: 'q', chatMode: 'quick', filters: { people: PEOPLE } }, 'chat');
    expect(input).to.not.equal(null);
    expect(input!.filters).to.deep.equal({ people: PEOPLE });
  });

  it('the run input takes the normalised filters, never the raw ones', () => {
    const input = chatTurnInput(
      { query: 'q', chatMode: 'quick', filters: { people: [{ roles: [' Author '], emails: [' A@X.io '] }] } },
      'chat',
    );
    expect(input!.filters).to.deep.equal({ people: [{ roles: ['author'], emails: ['a@x.io'] }] });
  });

  it('a run carrying people requires turn_filters, which is never guarded', () => {
    expect(GUARDED_WORKER_FEATURES).to.not.include(TURN_FILTERS_FEATURE);
    const needs = (input: RunInputSnapshot): string[] => admissionRequirements({ agentKey: 'a1', input }).features;
    expect(needs({ ...BASE, filters: { people: PEOPLE } })).to.include(TURN_FILTERS_FEATURE);
    expect(needs({ ...BASE, filters: { apps: ['a'] } })).to.not.include(TURN_FILTERS_FEATURE);
    expect(carriesTurnFilters({ ...BASE, filters: {} })).to.equal(false);
  });

  it('a claim sends the people whatever the run requires: no claim strips them', () => {
    const input = { ...BASE, filters: { people: PEOPLE } };
    const sent = workerInput({ input, requires: { foldVersion: 1, features: [] } } as never);
    expect(sent?.filters).to.deep.equal({ people: PEOPLE });
  });

  it("a child run inherits the turn's people, and nothing else of its filters", () => {
    const parent = {
      ...goldenSpecSubject().run,
      input: { ...BASE, filters: { apps: ['app-1'], people: PEOPLE } },
    } as HarnessRun;
    const child = childInput(parent, 'Find the owner', null);
    expect(child.filters).to.deep.equal({ people: PEOPLE });
    expect(admissionRequirements({ input: child }).features).to.include(TURN_FILTERS_FEATURE);
    const plain = childInput(goldenSpecSubject().run as HarnessRun, 'Find the owner', null);
    expect(plain.filters).to.deep.equal({});
  });

  describe('appliedFilters in a run input', () => {
    const body = (appliedFilters: unknown) => ({ query: 'q', idempotencyKey: 'k-1', appliedFilters });

    it('takes what the chat routes take', () => {
      const parsed = admissionBodySchema.safeParse(
        body({ people: [{ roles: ['author'], ids: ['p1'], labels: ['Priya'] }] }),
      );
      expect(parsed.success).to.equal(true);
    });

    for (const [name, value] of [
      ['more than five people clauses', { people: Array(6).fill({ roles: ['author'], ids: ['p1'], labels: [] }) }],
      ['a role outside the registry', { people: [{ roles: ['boss'], ids: ['p1'], labels: [] }] }],
      ['a person id past the id limit', { people: [{ roles: ['author'], ids: ['x'.repeat(257)], labels: [] }] }],
      ['more than twenty ids', { people: [{ roles: ['author'], ids: Array(21).fill('p'), labels: [] }] }],
      ['a label past its limit', { people: [{ roles: ['author'], ids: ['p1'], labels: ['x'.repeat(201)] }] }],
    ] as const) {
      it(`refuses ${name}`, () => {
        expect(admissionBodySchema.safeParse(body(value)).success).to.equal(false);
        expect(runInputSchema.safeParse({ query: 'q', appliedFilters: value }).success).to.equal(false);
      });
    }
  });
});
