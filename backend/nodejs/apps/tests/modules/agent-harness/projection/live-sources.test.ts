import { expect } from 'chai';
import sinon from 'sinon';
import { LiveSources } from '../../../../src/modules/agent-harness/projection/live-sources';
import { liveCitation, recordCitation, webCitation } from '../support/citations';

const REC_1 = recordCitation('rec-1', 1);
const REC_2 = recordCitation('rec-2', 2);

describe('agent-harness projection: what the asker of a running answer can open of its sources', () => {
  let clock: sinon.SinonFakeTimers;
  let open: string[];
  let check: sinon.SinonStub<[readonly string[]], Promise<ReadonlySet<string>>>;
  let brought: sinon.SinonStub<[], Promise<ReadonlySet<string>>>;
  let sources: LiveSources;

  beforeEach(() => {
    clock = sinon.useFakeTimers();
    open = ['rec-1', 'rec-2'];
    check = sinon.stub<[readonly string[]], Promise<ReadonlySet<string>>>().callsFake(() => Promise.resolve(new Set(open)));
    brought = sinon.stub<[], Promise<ReadonlySet<string>>>().resolves(new Set());
    sources = new LiveSources(check, brought);
  });
  afterEach(() => {
    clock.restore();
  });

  it('a source shows once the check says it is open; a web page and their own live item are never asked about', async () => {
    expect(sources.reason(REC_1)).to.equal('unverifiable');
    expect(sources.reason(webCitation(3))).to.equal(undefined);
    open = ['rec-1'];
    await sources.refresh([REC_1, REC_2, webCitation(3), liveCitation('mail-1', 4)]);
    expect(check.args).to.deep.equal([[['rec-1', 'rec-2']]]);
    expect([sources.reason(REC_1), sources.reason(REC_2)]).to.deep.equal([undefined, 'denied']);
    expect(sources.confirmed()).to.equal(false);
  });

  it('asks once for a list that repeats, at once for a new source, and again for all of them after a while', async () => {
    await sources.refresh([REC_1]);
    expect(sources.refresh([REC_1])).to.equal(undefined);
    expect(sources.refresh([])).to.equal(undefined);
    await sources.refresh([REC_1, REC_2]);
    expect(check.args.map(([ids]) => ids)).to.deep.equal([['rec-1'], ['rec-1', 'rec-2']]);
    clock.tick(5000);
    open = [];
    expect(sources.refresh([])).to.equal(undefined);
    await clock.tickAsync(0);
    expect(check.callCount).to.equal(3);
    expect([sources.reason(REC_1), sources.reason(REC_2)]).to.deep.equal(['denied', 'denied']);
  });

  it('what a service agent read shows without asking the check, but for what the asker brought, which is asked about', async () => {
    open = [];
    brought.resolves(new Set(['rec-2']));
    sources.readAsAgent([REC_1, REC_2]);
    expect(sources.reason(REC_1)).to.equal('unverifiable');
    await sources.refresh([REC_1, REC_2]);
    expect(check.args).to.deep.equal([[['rec-2']]]);
    expect([sources.reason(REC_1), sources.reason(REC_2)]).to.deep.equal([undefined, 'denied']);
    await sources.refresh([REC_1], { afresh: true });
    expect(brought.callCount).to.equal(1);
  });

  it('what they brought that can not be read confirms nothing a service agent read, and is read again with the next check', async () => {
    brought.onFirstCall().rejects(new Error('down'));
    sources.readAsAgent([REC_1]);
    await sources.refresh([REC_1]);
    expect(sources.reason(REC_1)).to.equal('unverifiable');
    await sources.refresh([], { afresh: true });
    expect(sources.reason(REC_1)).to.equal(undefined);
  });

  it('a file they send while the answer is written is asked about, and a source later read as an agent is asked again', async () => {
    open = [];
    await sources.refresh([REC_1]);
    expect(sources.reason(REC_1)).to.equal('denied');
    sources.readAsAgent([REC_1]);
    await sources.refresh([]);
    expect(sources.reason(REC_1)).to.equal(undefined);
    sources.bringsNow([{ recordId: 'rec-1' }, null, {}]);
    await sources.refresh([]);
    expect(sources.reason(REC_1)).to.equal('denied');
  });

  it('asked afresh, nothing said before counts: a check that fails leaves every source hidden', async () => {
    await sources.refresh([REC_1]);
    expect(sources.reason(REC_1)).to.equal(undefined);
    check.rejects(new Error('down'));
    await sources.refresh([REC_1], { afresh: true });
    expect(sources.reason(REC_1)).to.equal('unverifiable');
  });

  it('a slow check is waited for no longer than its limit; its answer counts when it comes', async () => {
    let answer: (ids: ReadonlySet<string>) => void = () => undefined;
    check.returns(new Promise((resolve) => (answer = resolve)));
    const waited = sources.refresh([REC_1], { waitMs: 500 });
    clock.tick(500);
    await waited;
    expect(sources.reason(REC_1)).to.equal('unverifiable');
    answer(new Set(['rec-1']));
    await clock.tickAsync(0);
    expect(sources.reason(REC_1)).to.equal(undefined);
  });

  const answersAfter = (ms: number) =>
    check.callsFake(() => new Promise((resolve) => setTimeout(() => resolve(new Set(open)), ms)));

  for (const again of ['after a while', 'when a reply ends'] as const) {
    it(`asked about again ${again}, a slow check holds nothing back and changes nothing until it answers`, async () => {
      await sources.refresh([REC_1, REC_2]);
      answersAfter(800);
      open = ['rec-1'];
      if (again === 'after a while') clock.tick(5000);
      expect(sources.refresh([REC_1, REC_2], { due: again === 'when a reply ends' })).to.equal(undefined);
      await clock.tickAsync(799);
      expect([sources.reason(REC_1), sources.reason(REC_2)]).to.deep.equal([undefined, undefined]);
      await clock.tickAsync(1);
      expect([sources.reason(REC_1), sources.reason(REC_2)]).to.deep.equal([undefined, 'denied']);
    });
  }

  it('a new source waits for a slow check; those already shown stay', async () => {
    await sources.refresh([REC_1]);
    answersAfter(800);
    const waited = sources.refresh([REC_1, REC_2]);
    await clock.tickAsync(500);
    await waited;
    expect([sources.reason(REC_1), sources.reason(REC_2)]).to.deep.equal([undefined, 'unverifiable']);
    await clock.tickAsync(300);
    expect([sources.reason(REC_1), sources.reason(REC_2)]).to.deep.equal([undefined, undefined]);
  });

  it('a check that never answers hides what was shown once its own limit is over', async () => {
    await sources.refresh([REC_1]);
    check.returns(new Promise(() => undefined));
    expect(sources.refresh([REC_1], { due: true })).to.equal(undefined);
    await clock.tickAsync(4999);
    expect(sources.reason(REC_1)).to.equal(undefined);
    await clock.tickAsync(1);
    expect(sources.reason(REC_1)).to.equal('unverifiable');
  });

  it('an answer that comes after a newer check was heard says nothing', async () => {
    let late: (ids: ReadonlySet<string>) => void = () => undefined;
    check.onFirstCall().returns(new Promise((resolve) => (late = resolve)));
    const first = sources.refresh([REC_1]);
    open = [];
    await sources.refresh([REC_1], { afresh: true });
    late(new Set(['rec-1']));
    await first;
    expect(sources.reason(REC_1)).to.equal('denied');
  });

  it('what was read as a service agent is shown without asking the check', async () => {
    sources.readAsAgent([REC_1]);
    open = [];
    await sources.refresh([REC_1], { afresh: true });
    expect(check.called).to.equal(false);
    await sources.refresh([REC_1, REC_2]);
    expect(check.args).to.deep.equal([[['rec-2']]]);
    expect([sources.reason(REC_1), sources.reason(REC_2)]).to.deep.equal([undefined, 'denied']);
  });

  it('of what the tools read, only what was asked about and is not open is hidden', async () => {
    open = ['rec-1'];
    await sources.refresh([REC_1, REC_2]);
    const read = (recordId: string) => ({ metadata: { recordId } });
    expect(['rec-1', 'rec-2', 'rec-3'].map((id) => sources.hides(read(id)))).to.deep.equal([false, true, false]);
  });
});
