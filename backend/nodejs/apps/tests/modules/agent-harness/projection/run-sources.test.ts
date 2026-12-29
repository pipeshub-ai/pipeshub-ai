import { expect } from 'chai';
import type { JournalEvent } from '../../../../src/modules/agent-harness/domain/journal';
import { RunJournals } from '../../../../src/modules/agent-harness/projection/run-sources';

const event = (seq: number) =>
  ({
    runId: 'run-1',
    seq,
    type: 'model.response',
    data: {},
  }) as unknown as JournalEvent;

describe('RunJournals: reads that overlap', () => {
  /** Every read waits for its own `settles`; `after` of each is kept. */
  const following = () => {
    const settles: Array<{
      after: number;
      done: (events: JournalEvent[]) => void;
      fail: (error: Error) => void;
    }> = [];
    const journals = new RunJournals(
      (_runId, after) =>
        new Promise((done, fail) => settles.push({ after, done, fail })),
    );
    journals.follow('run-1');
    const seen: number[] = [];
    return {
      journals,
      settles,
      seen,
      next: () => journals.next(({ seq }) => seen.push(seq)),
    };
  };

  it('one that began before the one that fails does not make up for it; one that began after it does', async () => {
    const { journals, settles, seen, next } = following();
    const older = next();
    const newer = next();
    settles[1]!.fail(new Error('down'));
    await newer;
    settles[0]!.done([event(1)]);
    await older;
    expect(journals.isUnread).to.equal(true);
    const last = next();
    expect(settles[2]!.after).to.equal(1);
    settles[2]!.done([event(2)]);
    await last;
    expect([journals.isUnread, seen]).to.deep.equal([false, [1, 2]]);
  });

  it('one that began after the one that fails has read all it could have', async () => {
    const { journals, settles, seen, next } = following();
    const older = next();
    const newer = next();
    expect(settles.map(({ after }) => after)).to.deep.equal([0, 0]);
    settles[0]!.fail(new Error('down'));
    await older;
    expect(journals.isUnread).to.equal(true);
    settles[1]!.done([event(1)]);
    await newer;
    expect([journals.isUnread, seen]).to.deep.equal([false, [1]]);
  });
});
