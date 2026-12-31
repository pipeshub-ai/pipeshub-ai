/// <reference types="mocha" />
import { expect } from 'chai';
import fs from 'fs';
import path from 'path';
import sinon from 'sinon';
import {
  PlaceCaps,
  PlaceKind,
  PlaceRule,
  Places,
  PlacesBusy,
  Ticket,
  WORKING_CAPS,
} from '../../../src/modules/custom_source/places';

interface Step {
  take?: string;
  times?: number;
  org?: string;
  source?: string;
  kind?: PlaceKind;
  held?: boolean;
  refused?: boolean;
  release?: string;
  granted?: string[];
  retryAfter?: number;
}

const SHARED = JSON.parse(
  fs.readFileSync(
    path.resolve(
      __dirname,
      '../../../../../../contracts/custom-source/places-cases.json',
    ),
    'utf8',
  ),
) as {
  caps: PlaceCaps;
  cases: Array<{ name: string; caps?: Partial<PlaceCaps>; steps: Step[] }>;
};

describe('custom source places', () => {
  it('the shared cases use the limits of this install', () => {
    expect(SHARED.caps).to.deep.equal(WORKING_CAPS);
  });

  for (const shared of SHARED.cases) {
    it(shared.name, () => {
      const rule = new PlaceRule({ ...SHARED.caps, ...shared.caps });
      const tickets = new Map<string, Ticket>();
      const names = new Map<Ticket, string>();
      for (const step of shared.steps) {
        if (step.take !== undefined) {
          const asked =
            step.times === undefined
              ? [step.take]
              : Array.from(
                  { length: step.times },
                  (_, index) => `${step.take!}#${index + 1}`,
                );
          for (const name of asked) {
            const ticket = rule.request(
              step.org!,
              step.source!,
              step.kind ?? 'normal',
            );
            tickets.set(name, ticket);
            names.set(ticket, name);
            expect(rule.holds(ticket), name).to.equal(step.held);
            if (!step.held) {
              expect(rule.waits(ticket), name).to.equal(!step.refused);
            }
          }
        } else if (step.release !== undefined) {
          const granted = rule.release(tickets.get(step.release)!);
          expect(
            granted.map((ticket) => names.get(ticket)),
            `release ${step.release}`,
          ).to.deep.equal(step.granted);
        } else {
          expect(rule.retryAfterSeconds(step.org!)).to.equal(step.retryAfter);
        }
      }
    });
  }

  describe('waiting', () => {
    let clock: sinon.SinonFakeTimers;
    const one = { ...WORKING_CAPS, process: 1, urgent: 0 };

    beforeEach(() => {
      clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    });
    afterEach(() => clock.restore());

    const outcome = (taking: Promise<() => void>) =>
      taking.then(
        (release) => ({ release, error: undefined }),
        (error: unknown) => ({ release: undefined, error }),
      );

    it('gives a waiting request the place when it is given back', async () => {
      const places = new Places(one);
      const release = await places.take('o1', 's1', 'normal');
      const waiting = outcome(places.take('o2', 's2', 'normal'));
      release();
      expect((await waiting).release).to.be.a('function');
    });

    it('is busy after five seconds, and the place it asked for stays free', async () => {
      const places = new Places(one);
      const release = await places.take('o1', 's1', 'normal');
      const waiting = outcome(places.take('o2', 's2', 'normal'));
      await clock.tickAsync(5_000);
      const { error } = await waiting;
      expect(error).to.be.instanceOf(PlacesBusy);
      expect((error as PlacesBusy).retryAfterSeconds).to.equal(1);
      release();
      expect(await places.take('o3', 's3', 'normal')).to.be.a('function');
    });

    it('is busy at once when the org has too many waiting', async () => {
      const places = new Places({ ...one, waiting: 1, urgentWaiting: 0 });
      await places.take('o1', 's1', 'normal');
      void outcome(places.take('o2', 's2', 'normal'));
      const { error } = await outcome(places.take('o2', 's2', 'normal'));
      expect(error).to.be.instanceOf(PlacesBusy);
      expect((error as PlacesBusy).retryAfterSeconds).to.equal(1);
    });

    it('keeps nothing for a caller who went away while waiting', async () => {
      const places = new Places(one);
      const release = await places.take('o1', 's1', 'normal');
      const gone = new AbortController();
      const waiting = outcome(places.take('o2', 's2', 'normal', gone.signal));
      gone.abort();
      expect((await waiting).error).to.equal(gone.signal.reason);
      release();
      release();
      expect(await places.take('o3', 's3', 'normal')).to.be.a('function');
    });
  });
});
