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
  let sources: LiveSources;

  beforeEach(() => {
    clock = sinon.useFakeTimers();
    open = ['rec-1', 'rec-2'];
    check = sinon.stub<[readonly string[]], Promise<ReadonlySet<string>>>().callsFake(() => Promise.resolve(new Set(open)));
    sources = new LiveSources(check);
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
    await sources.refresh([]);
    expect(check.callCount).to.equal(3);
    expect([sources.reason(REC_1), sources.reason(REC_2)]).to.deep.equal(['denied', 'denied']);
  });

  it('asked afresh, nothing said before counts: a check that fails leaves every source hidden', async () => {
    await sources.refresh([REC_1]);
    expect(sources.reason(REC_1)).to.equal(undefined);
    check.rejects(new Error('down'));
    await sources.refresh([REC_1], { afresh: true });
    expect(sources.reason(REC_1)).to.equal('unverifiable');
  });

  it('a slow check is waited for no longer than its limit; its answer counts when it comes', async () => {
    let answer = (_ids: ReadonlySet<string>): void => undefined;
    check.returns(new Promise((resolve) => (answer = resolve)));
    const waited = sources.refresh([REC_1], { waitMs: 500 });
    clock.tick(500);
    await waited;
    expect(sources.reason(REC_1)).to.equal('unverifiable');
    answer(new Set(['rec-1']));
    await clock.tickAsync(0);
    expect(sources.reason(REC_1)).to.equal(undefined);
  });

  it('an answer that comes after a newer check was heard says nothing', async () => {
    let late = (_ids: ReadonlySet<string>): void => undefined;
    check.onFirstCall().returns(new Promise((resolve) => (late = resolve)));
    const first = sources.refresh([REC_1]);
    open = [];
    await sources.refresh([REC_1], { afresh: true });
    late(new Set(['rec-1']));
    await first;
    expect(sources.reason(REC_1)).to.equal('denied');
  });

  it('what was read as a service agent is shown without asking', async () => {
    sources.readAsAgent([REC_1]);
    expect(sources.refresh([REC_1], { afresh: true })).to.equal(undefined);
    open = [];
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
