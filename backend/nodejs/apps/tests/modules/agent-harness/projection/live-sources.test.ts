import { expect } from 'chai';
import sinon from 'sinon';
import { LiveSources, MAX_PAUSED, type OwnSources } from '../../../../src/modules/agent-harness/projection/live-sources';
import { orgContextStorage, asAccount, getCurrentOrgId } from '../../../../src/libs/context/orgContext';
import { knowledgeLimitOf, runWithRequestContext } from '../../../../src/libs/context/request-context';
import { liveCitation, recordCitation, webCitation } from '../support/citations';

const REC_1 = recordCitation('rec-1', 1);
const REC_2 = recordCitation('rec-2', 2);

describe('agent-harness projection: what the asker of a running answer can open of its sources', () => {
  let clock: sinon.SinonFakeTimers;
  let open: string[];
  let brought: sinon.SinonStub<[], Promise<ReadonlySet<string>>>;
  let check: sinon.SinonStub<[readonly string[]], Promise<OwnSources>>;
  /** What a check says of `asked` when `can` are the ones that can be opened. */
  const said = (asked: readonly string[], can: readonly string[] = open): OwnSources => ({
    open: new Set(asked.filter((id) => can.includes(id))),
    denied: new Set(asked.filter((id) => !can.includes(id))),
  });
  let sources: LiveSources;

  beforeEach(() => {
    clock = sinon.useFakeTimers();
    open = ['rec-1', 'rec-2'];
    check = sinon.stub<[readonly string[]], Promise<OwnSources>>().callsFake((asked) => Promise.resolve(said(asked)));
    brought = sinon.stub<[], Promise<ReadonlySet<string>>>().resolves(new Set());
    sources = new LiveSources(check, brought);
  });
  afterEach(() => {
    sources.close();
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
    open = [];
    clock.tick(5000);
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

  it('a file they send while the answer is written is asked about', async () => {
    open = [];
    sources.readAsAgent([REC_1]);
    await sources.refresh([REC_1]);
    expect(sources.reason(REC_1)).to.equal(undefined);
    sources.bringsNow([{ recordId: 'rec-1' }, null, {}]);
    await sources.refresh([]);
    expect([sources.reason(REC_1), sources.lost]).to.deep.equal(['denied', true]);
  });

  it('a source no check could tell, later read as an agent, shows with the next check', async () => {
    check.onFirstCall().resolves({ open: new Set(), denied: new Set() });
    await sources.refresh([REC_1]);
    expect(sources.reason(REC_1)).to.equal('unverifiable');
    open = [];
    sources.readAsAgent([REC_1]);
    await sources.refresh([]);
    await clock.tickAsync(5000);
    expect([sources.reason(REC_1), sources.lost, check.callCount, sources.passes()]).to.deep.equal([undefined, false, 1, undefined]);
  });

  it('uncited, what a service agent read is lost only where the asker brought it, or read or was given it as well', async () => {
    open = [];
    const cases: Array<[() => void, boolean]> = [
      [() => undefined, false],
      [() => brought.resolves(new Set(['rec-1'])), true],
      [() => sources.bringsNow([{ recordId: 'rec-1' }]), true],
      [() => sources.watchGiven({ recordIds: ['rec-1'], complete: true }), true],
    ];
    for (const [asWell, isLost] of cases) {
      brought.resolves(new Set());
      sources = new LiveSources(check, brought);
      expect(sources.watchAsAgent(['rec-1'])).to.equal(true);
      expect(sources.watchAsAgent(['rec-1'])).to.equal(false);
      asWell();
      await sources.refresh([], { afresh: true });
      expect(sources.lost, asWell.toString()).to.equal(isLost);
      sources.close();
    }
  });

  it('asked afresh, nothing said before counts: a check that fails leaves every source hidden', async () => {
    await sources.refresh([REC_1]);
    expect(sources.reason(REC_1)).to.equal(undefined);
    check.rejects(new Error('down'));
    await sources.refresh([REC_1], { afresh: true });
    expect(sources.reason(REC_1)).to.equal('unverifiable');
  });

  it('a slow check is waited for no longer than its limit; its answer counts when it comes', async () => {
    let answer: (found: OwnSources) => void = () => undefined;
    check.returns(new Promise((resolve) => (answer = resolve)));
    const waited = sources.refresh([REC_1], { waitMs: 500 });
    clock.tick(500);
    await waited;
    expect(sources.reason(REC_1)).to.equal('unverifiable');
    answer(said(['rec-1']));
    await clock.tickAsync(0);
    expect(sources.reason(REC_1)).to.equal(undefined);
  });

  const answersAfter = (ms: number) =>
    check.callsFake((asked) => new Promise((resolve) => setTimeout(() => resolve(said(asked)), ms)));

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
    let late: (found: OwnSources) => void = () => undefined;
    check.onFirstCall().returns(new Promise((resolve) => (late = resolve)));
    const first = sources.refresh([REC_1]);
    open = [];
    await sources.refresh([REC_1], { afresh: true });
    late(said(['rec-1'], ['rec-1']));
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

  describe('a source of the answer that is not open to its asker any more', () => {
    let told: number;
    beforeEach(() => {
      told = 0;
      sources.onLost(() => (told += 1));
    });

    it('cited, read or given: a check that says so loses the answer, once and for good', async () => {
      const learnt: Array<(live: LiveSources) => void> = [
        (live) => void live.refresh([REC_1]),
        (live) => live.watch(['rec-1']),
        (live) => live.watchGiven({ recordIds: ['rec-1'], complete: true }),
        (live) => live.watchGiven({ recordIds: [], picked: ['rec-1'], complete: true }),
      ];
      for (const learn of learnt) {
        open = ['rec-1'];
        let lost = 0;
        const live = new LiveSources(check);
        live.onLost(() => (lost += 1));
        learn(live);
        await live.refresh([], { afresh: true });
        expect(live.lost).to.equal(false);
        open = [];
        await live.refresh([], { afresh: true });
        expect([live.lost, lost]).to.deep.equal([true, 1]);
        open = ['rec-1'];
        const asked = check.callCount;
        expect(live.refresh([REC_1], { afresh: true })).to.equal(undefined);
        await clock.tickAsync(20_000);
        expect([live.lost, lost, check.callCount]).to.deep.equal([true, 1, asked]);
        live.close();
      }
    });

    it('a check that fails, hangs or leaves a source out loses nothing', async () => {
      sources.watch(['rec-1']);
      check.rejects(new Error('down'));
      await sources.refresh([REC_2], { afresh: true });
      check.resolves({ open: new Set(), denied: new Set() });
      await sources.refresh([], { afresh: true });
      check.returns(new Promise(() => undefined));
      void sources.refresh([], { afresh: true });
      await clock.tickAsync(20_000);
      expect([sources.lost, told]).to.deep.equal([false, 0]);
    });

    it('a picked filter counts like a record: the check does not say whether it is missing or not accessible', async () => {
      open = [];
      sources.watchGiven({ recordIds: [], picked: ['app'], complete: true });
      await sources.refresh([], { afresh: true });
      expect(sources.lost).to.equal(true);
    });

    it('the clock asks about everything in one call, whatever is said meanwhile, and stops with the stream', async () => {
      sources.watch(['rec-2']);
      await sources.refresh([REC_1]);
      check.resetHistory();
      await clock.tickAsync(30_000);
      expect(check.args.map(([ids]) => ids)).to.deep.equal(Array(6).fill(['rec-1', 'rec-2']));
      open = ['rec-1'];
      await clock.tickAsync(5000);
      expect([sources.lost, told]).to.deep.equal([true, 1]);
      expect(clock.countTimers()).to.equal(0);

      const other = new LiveSources(check);
      other.watch(['rec-1']);
      await other.refresh([], { afresh: true });
      other.close();
      check.resetHistory();
      await clock.tickAsync(30_000);
      expect([check.callCount, clock.countTimers()]).to.deep.equal([0, 0]);
    });

    for (const knowledgeLimit of [{ apps: ['app-1'], recordGroups: [], records: [] }, undefined]) {
      it(`every check is held to ${knowledgeLimit === undefined ? 'no limit when the token has none' : "the token's limit"}, whoever's turn it runs in, and a loss is told in the asker's organization`, async () => {
        const limits: unknown[] = [];
        const orgs: unknown[] = [];
        check.callsFake((asked) => {
          limits.push(knowledgeLimitOf('user-1'));
          return Promise.resolve(said(asked));
        });
        const live = await asAccount('org-1', 'user-1', 'test', () =>
          runWithRequestContext({ rootId: 'web-1', userId: 'user-1', knowledgeLimit }, async () => {
            const made = new LiveSources(check);
            made.onLost(() => orgs.push(getCurrentOrgId(), knowledgeLimitOf('user-1')));
            await made.refresh([REC_1], { afresh: true });
            return made;
          }),
        );
        await clock.tickAsync(5000);
        // A frame brought by a reader that another request of theirs started.
        const others = { apps: ['app-2'], recordGroups: [], records: [] };
        await runWithRequestContext({ rootId: 'web-2', userId: 'user-1', knowledgeLimit: others }, () => live.refresh([REC_1], { afresh: true }));
        expect(limits).to.deep.equal([knowledgeLimit, knowledgeLimit, knowledgeLimit]);
        open = [];
        await clock.tickAsync(5000);
        expect(live.lost).to.equal(true);
        expect(orgs).to.deep.equal(['org-1', knowledgeLimit]);
        expect(orgContextStorage.getStore()).to.equal(undefined);
      });
    }

    it('what they brought, not read the first time, is read again by the clock as in their request', async () => {
      const orgs: unknown[] = [];
      brought.callsFake(async () => {
        orgs.push(getCurrentOrgId());
        if (orgs.length === 1) throw new Error('down');
        return new Set(['rec-1']);
      });
      const live = await asAccount('org-1', 'user-1', 'test', async () => {
        const made = new LiveSources(check, brought);
        made.watchAsAgent(['rec-1']);
        await made.refresh([], { afresh: true });
        return made;
      });
      await clock.tickAsync(5000);
      expect(orgs).to.deep.equal(['org-1', 'org-1']);
      live.close();
    });

    it('only the clock says that it asks again', async () => {
      sources.watch(['rec-1']);
      check.rejects(new Error('down'));
      const held = sources.confirm();
      await clock.tickAsync(5000);
      await held;
      check.callsFake((asked) => Promise.resolve(said(asked)));
      await clock.tickAsync(15_000);
      await sources.refresh([REC_1], { afresh: true });
      expect((check.args as unknown[][]).map(([, again]) => again)).to.deep.equal([undefined, true, true, true, undefined]);
    });

    it('the clock asks nothing beside a check of its own that is still out', async () => {
      sources.watch(['rec-1']);
      await sources.refresh([], { afresh: true });
      check.resetHistory();
      answersAfter(4000);
      await clock.tickAsync(5000);
      expect(check.callCount).to.equal(1);
      await clock.tickAsync(4999);
      expect(check.callCount).to.equal(1);
    });

    it('a denial counts though a newer check of fewer sources was heard first', async () => {
      sources.watch(['rec-2']);
      let late: (found: OwnSources) => void = () => undefined;
      check.onFirstCall().returns(new Promise((resolve) => (late = resolve)));
      sources.brought();
      await sources.refresh([REC_1]);
      expect(check.args.map(([ids]) => ids)).to.deep.equal([['rec-2'], ['rec-1']]);
      late(said(['rec-2'], []));
      await clock.tickAsync(0);
      expect(sources.lost).to.equal(true);
    });

    describe('the first words after something new', () => {
      beforeEach(() => {
        sources.watch(['rec-1']);
        sources.brought();
      });

      it('go out on the check that started with it when that is no older than a second, and wait once', async () => {
        await clock.tickAsync(1000);
        await sources.ready();
        expect(check.callCount).to.equal(1);
        expect(sources.ready()).to.equal(undefined);
      });

      it('wait for another one when it is older: passed at 0.1 s, lost at 0.6 s, first word at 3 s', async () => {
        await clock.tickAsync(600);
        open = [];
        await clock.tickAsync(2400);
        expect(sources.lost).to.equal(false);
        await sources.ready();
        expect([check.callCount, sources.lost]).to.deep.equal([2, true]);
      });

      it('wait on after a check that fails, hangs or leaves a source out, until one answers, one is closed or the run ends', async () => {
        const goes = async (): Promise<boolean> => {
          let gone = false;
          void (sources.passes() ?? Promise.resolve()).then(() => (gone = true));
          await clock.tickAsync(0);
          return gone;
        };
        for (const breaks of [
          () => check.rejects(new Error('down')),
          () => check.returns(new Promise(() => undefined)),
          () => check.resolves({ open: new Set(), denied: new Set() }),
        ]) {
          expect(await goes()).to.equal(true);
          breaks();
          await clock.tickAsync(10_000);
          expect([await goes(), sources.lost, sources.silenced]).to.deep.equal([false, false, false]);
          check.resetBehavior();
          check.callsFake((asked) => Promise.resolve(said(asked)));
          await clock.tickAsync(30_000);
          expect(await goes(), 'once a check answers').to.equal(true);
        }
        check.rejects(new Error('down'));
        await clock.tickAsync(10_000);
        const waiting = sources.passes();
        sources.end();
        await waiting;
        expect([sources.lost, sources.silenced, sources.passes()]).to.deep.equal([false, true, undefined]);
      });

      it('while no check answers one is asked at 5, 10, 20, 40 s and then every 30 s, whatever else the run reads', async () => {
        const at: number[] = [];
        const from = Date.now();
        check.callsFake(() => {
          at.push(Date.now() - from);
          return Promise.reject(new Error('down'));
        });
        for (let s = 0; s < 130; s += 1) {
          await clock.tickAsync(1000);
          if (s <= 5) continue;
          sources.watch([`more-${String(s)}`]);
          sources.brought();
          void sources.ready();
          void sources.refresh([recordCitation(`cited-${String(s)}`, s)]);
        }
        expect(at.map((ms) => ms / 1000)).to.deep.equal([5, 10, 20, 40, 70, 100, 130]);
      });

      it('checks that are out together: the newest that got no answer counts, and all of them are one miss', async () => {
        check.returns(new Promise(() => undefined));
        await clock.tickAsync(3000);
        void sources.ready();
        void sources.refresh([], { afresh: true });
        await clock.tickAsync(5000);
        expect(sources.isPaused).to.equal(true);
        check.callsFake((asked) => Promise.resolve(said(asked)));
        await clock.tickAsync(7000);
        expect([sources.isPaused, sources.passes()]).to.deep.equal([false, undefined]);
      });

      it('go on only after a check of what the run read during the pause as well', async () => {
        check.rejects(new Error('down'));
        await clock.tickAsync(5000);
        let answer: () => void = () => undefined;
        check.callsFake((asked) => new Promise((resolve) => (answer = () => { resolve(said(asked)); })));
        await clock.tickAsync(5000);
        sources.watch(['rec-late']);
        sources.brought();
        let gone = false;
        void sources.passes()?.then(() => (gone = true));
        answer();
        await clock.tickAsync(0);
        expect([gone, check.lastCall.args[0]]).to.deep.equal([false, ['rec-1', 'rec-late']]);
        answer();
        await clock.tickAsync(0);
        expect([gone, sources.lost]).to.deep.equal([true, true]);
      });

      it('a run that reads on during every check: each answer lets go what came before it was asked, in order', async () => {
        check.rejects(new Error('down'));
        await clock.tickAsync(5000);
        const answers: Array<() => void> = [];
        check.resetHistory();
        check.callsFake((asked) => new Promise((resolve) => answers.push(() => { resolve(said(asked, asked)); })));
        const gone: string[] = [];
        const frame = (name: string, size = 1) => {
          sources.holdsBack(size);
          void sources.passes(sources.mark)?.then(() => gone.push(name));
        };
        const reads = (id: string) => {
          sources.watch([id]);
          sources.brought();
        };
        frame('before', MAX_PAUSED - 1);
        await clock.tickAsync(5000);
        for (const n of [1, 2, 3]) {
          reads(`rec-more-${n}`);
          frame(`after ${n}`);
          expect(answers, 'one check at a time').to.have.length(1);
          answers.shift()!();
          await clock.tickAsync(0);
          expect(gone).to.deep.equal(['before', 'after 1', 'after 2'].slice(0, n));
          expect(sources.isPaused).to.equal(true);
        }
        expect(check.args.at(-1)![0]).to.deep.equal(['rec-1', 'rec-more-1', 'rec-more-2', 'rec-more-3']);
        frame('late', MAX_PAUSED - 1);
        expect(sources.silenced, 'what went no longer counts as waiting').to.equal(false);
        // The newest check gets no answer: even what an earlier one covered waits again.
        await clock.tickAsync(5000);
        expect(sources.passes(0)).to.not.equal(undefined);
      });

      it('too much waits: it is left out, nothing more is asked, and no word goes out until the end', async () => {
        check.rejects(new Error('down'));
        await clock.tickAsync(5000);
        const waiting = sources.passes();
        sources.holdsBack(MAX_PAUSED);
        expect([sources.isPaused, sources.silenced]).to.deep.equal([true, false]);
        sources.holdsBack(1);
        await waiting;
        const asked = check.callCount;
        await clock.tickAsync(120_000);
        expect([sources.silenced, sources.lost, sources.passes(), check.callCount - asked]).to.deep.equal([true, false, undefined, 0]);
      });

      it('a check that hangs is waited for no longer than its limit; then, as after one that failed, the pause holds them', async () => {
        for (const breaks of [() => check.returns(new Promise(() => undefined)), () => check.rejects(new Error('down'))]) {
          breaks();
          sources.brought();
          await clock.tickAsync(100);
          let ready = false;
          void (sources.ready() ?? Promise.resolve()).then(() => (ready = true));
          await clock.tickAsync(5000);
          expect([ready, sources.lost, sources.isPaused]).to.deep.equal([true, false, true]);
          check.resetBehavior();
          check.callsFake((asked) => Promise.resolve(said(asked)));
          await clock.tickAsync(20_000);
          expect(sources.isPaused).to.equal(false);
        }
      });
    });

    describe('something it rests on could not be read (`unread`)', () => {
      it('once it is, and names nothing, a pause with nothing to ask about ends', async () => {
        let reads = 0;
        sources.unread(async () => {
          if ((reads += 1) < 3) throw new Error('down');
          sources.brought(false);
        });
        await clock.tickAsync(100);
        expect(sources.isPaused).to.equal(true);
        let went = false;
        void sources.passes()!.then(() => (went = true));
        await clock.tickAsync(20_000);
        expect([sources.isPaused, went, reads, check.callCount]).to.deep.equal([false, true, 3, 0]);
      });

      it('of two reads out together one succeeds, then the other fails: it is read again before anything goes on', async () => {
        const settles: Array<{ done: () => void; fail: (error: Error) => void }> = [];
        const read = sinon.stub().callsFake(() => new Promise<void>((done, fail) => settles.push({ done, fail })));
        read.onFirstCall().rejects(new Error('down'));
        sources.watch(['rec-1']);
        sources.unread(read);
        await clock.tickAsync(5000);
        void sources.refresh([], { afresh: true });
        expect(settles).to.have.length(2);
        settles[0]!.done();
        await clock.tickAsync(0);
        settles[1]!.fail(new Error('down'));
        await clock.tickAsync(0);
        expect(sources.isPaused).to.equal(true);
        read.rejects(new Error('down'));
        await clock.tickAsync(30_000);
        expect([sources.isPaused, read.callCount > 3]).to.deep.equal([true, true]);
        read.resolves();
        await clock.tickAsync(35_000);
        expect(sources.isPaused).to.equal(false);
      });

      for (const atOnce of [false, true]) {
        it(`of two reads out together the newer fails, then the older succeeds${atOnce ? ' at once' : ''}: it is read again before anything goes on`, async () => {
          const settles: Array<{ done: () => void; fail: (error: Error) => void }> = [];
          const read = sinon.stub().callsFake(() => new Promise<void>((done, fail) => settles.push({ done, fail })));
          read.onFirstCall().rejects(new Error('down'));
          sources.watch(['rec-1']);
          sources.unread(read);
          await clock.tickAsync(5000);
          void sources.refresh([], { afresh: true });
          expect(settles).to.have.length(2);
          settles[1]!.fail(new Error('down'));
          if (!atOnce) await clock.tickAsync(0);
          settles[0]!.done();
          await clock.tickAsync(0);
          read.rejects(new Error('down'));
          const reads = read.callCount;
          await clock.tickAsync(30_000);
          expect([sources.isPaused, read.callCount > reads]).to.deep.equal([true, true]);
          read.resolves();
          await clock.tickAsync(35_000);
          expect(sources.isPaused).to.equal(false);
        });
      }

      it('a check that was out before something could not be read again lets nothing go', async () => {
        const settles: Array<{ done: () => void; fail: (error: Error) => void }> = [];
        const read = sinon.stub().callsFake(() => new Promise<void>((done, fail) => settles.push({ done, fail })));
        read.onFirstCall().rejects(new Error('down'));
        let answer: () => void = () => undefined;
        check.onSecondCall().returns(new Promise((resolve) => (answer = () => resolve(said(['rec-1', 'rec-2'])))));
        sources.watch(['rec-1']);
        sources.unread(read);
        await clock.tickAsync(5000);
        void sources.refresh([], { afresh: true });
        expect(settles).to.have.length(2);
        // The newer read finds another source: all is asked about, and that check is out.
        sources.watch(['rec-2']);
        settles[1]!.done();
        await clock.tickAsync(0);
        expect([check.callCount, sources.isPaused]).to.deep.equal([2, true]);
        settles[0]!.fail(new Error('down'));
        await clock.tickAsync(0);
        sources.unread(read);
        let went = false;
        void sources.passes(sources.mark)!.then(() => (went = true));
        answer();
        await clock.tickAsync(0);
        expect([went, sources.isPaused]).to.deep.equal([false, true]);
        read.resolves();
        await clock.tickAsync(35_000);
        expect([went, sources.isPaused]).to.deep.equal([true, false]);
      });
    });

    it('nothing known: nothing is asked, nobody waits, no timer runs', () => {
      sources.brought();
      expect(sources.ready()).to.equal(undefined);
      expect([check.callCount, clock.countTimers()]).to.deep.equal([0, 0]);
    });
  });
});
