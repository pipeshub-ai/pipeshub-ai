import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { expect } from 'chai';
import { InMemoryRecordReadAccess } from '../../../src/modules/agent-harness/adapters/in-memory-record-access';
import { HarnessLogger } from '../../../src/modules/agent-harness/application/harness-log';
import {
  CitationViewer,
  SharedCitationService,
} from '../../../src/modules/agent-harness/application/shared-citations';
import { FOREIGN_TURN_STUB } from '../../../src/modules/agent-harness/domain/session-audience';
import { forkTranscript } from '../../../src/modules/agent-harness/domain/session-forks';
import {
  joinLabels,
  MAX_LABEL_MEMORIES,
  memoryHolders,
  parseTurnLabel,
  runLabel,
  TurnLabel,
  withMemories,
} from '../../../src/modules/agent-harness/domain/turn-labels';
import { MemoryHolderFixture } from './support/memory-holders';

const VECTOR = JSON.parse(
  readFileSync(join(__dirname, '../../../../../../contracts/harness/vectors/looked-up-memories.json'), 'utf8'),
) as { written: { entry: object }; read: Array<{ entry: object; memory: string | null }> };

type Line = [level: string, message: string, meta: Record<string, unknown>];

function recording(): { logger: HarnessLogger; lines: Line[] } {
  const lines: Line[] = [];
  const at = (level: string) => (message: string, meta: Record<string, unknown> = {}) => {
    lines.push([level, message, meta]);
  };
  return { lines, logger: { debug: at('debug'), info: at('info'), warn: at('warn'), error: at('error') } };
}

const ORG = 'org-1';
const indexed = (recordId: string) => ({ kind: 'indexed' as const, recordId });
const holding = (memories: string[], ...records: string[]): TurnLabel => ({
  complete: true,
  sources: records.map(indexed),
  memories,
});
const event = (type: string, data: Record<string, unknown>, runId = 'run-1') => ({ type, runId, data });

describe('agent-harness: the reader check of memory-derived answers (ADR-MEM-06 E4)', () => {
  describe('which memories reached a run, and how a label carries them', () => {
    it('collects the pinned, rendered and recall-tool memories of the run, never another run\'s', () => {
      const events = [
        event('run.spec_pinned', { spec: { extensions: { 'x.pipeshub': { memory: { recalled: ['m-pin'], writeScopes: [] } } } } }),
        event('x.pipeshub.memory.recalled', { entries: [{ memoryId: 'm-shown', scope: 'user', kind: 'fact', label: {} }] }),
        event('x.pipeshub.citations.recorded', { skillLabels: [{ memory: 'm-found', label: {} }, { label: {} }] }),
        event('x.pipeshub.memory.recalled', { entries: [{ memoryId: 'm-other' }] }, 'run-2'),
      ];
      expect(memoryHolders(events, 'run-1')).to.deep.equal(['m-found', 'm-pin', 'm-shown']);
    });

    it('reads a looked-up memory as the shared vector names it', () => {
      for (const { entry, memory } of VECTOR.read) {
        const events = [event('x.pipeshub.citations.recorded', { skillLabels: [entry] })];
        expect(memoryHolders(events, 'run-1'), JSON.stringify(entry)).to.deep.equal(memory === null ? [] : [memory]);
      }
    });

    it('counts the passages the pre-run packet gave (memory v2), not its header, and a label keeps them', () => {
      const ref = `passage:${'a'.repeat(64)}:0-1600`;
      const events = [
        event('loop.state_saved', {
          slots: { 'pre_run.memory_packet': { outcome: 'results', note: { key: 'memory.packet.run-1', refs: ['packet:header', ref], hash: 'h' } } },
        }),
        event('loop.state_saved', { slots: { 'pre_run.memory_packet': { outcome: 'none', text: 'nothing' } } }),
      ];
      expect(memoryHolders(events, 'run-1')).to.deep.equal([ref]);
      const label = runLabel([event('x.pipeshub.answer.finalized', { label: { complete: true, sources: [], integrity: 'first_party' } }), ...events], 'run-1');
      expect(parseTurnLabel(label)?.memories).to.deep.equal([ref]);
    });

    it('adds them to the own-work label without touching its sources or integrity; unknown stays unknown', () => {
      const events = [
        event('x.pipeshub.answer.finalized', { label: { complete: true, sources: [indexed('r1')], integrity: 'first_party' } }),
        event('x.pipeshub.memory.recalled', { entries: [{ memoryId: 'm1' }] }),
      ];
      expect(runLabel(events, 'run-1')).to.deep.equal({
        complete: true,
        sources: [indexed('r1')],
        integrity: 'first_party',
        memories: ['m1'],
      });
      expect(withMemories(null, ['m1'])).to.equal(null);
      expect(withMemories({ complete: false, sources: [] }, ['m1'])).to.deep.equal({ complete: false, sources: [] });
    });

    it('a join keeps every holder, so a restatement two turns later still carries them', () => {
      const first = holding(['m1']);
      const second = joinLabels([{ complete: true, sources: [] }, first]);
      const third = joinLabels([{ complete: true, sources: [indexed('r1')] }, second]);
      expect(third.memories).to.deep.equal(['m1']);
      expect(joinLabels([{ complete: true, sources: [] }]).memories).to.equal(undefined);
    });

    it('more holders than the cap is unknown, which only the actor sees', () => {
      const many = Array.from({ length: MAX_LABEL_MEMORIES }, (_, i) => `m${String(i)}`);
      expect(joinLabels([holding(many)]).complete).to.equal(true);
      expect(joinLabels([holding(many), holding(['one-more'])])).to.deep.equal({ complete: false, sources: [] });
      expect(withMemories(holding(many), ['one-more'])?.complete).to.equal(false);
    });

    it('a stored label with holders reads back; a malformed holder id is refused', () => {
      expect(parseTurnLabel(holding(['m1']))).to.deep.equal(holding(['m1']));
      expect(parseTurnLabel({ complete: true, sources: [], memories: [''] })).to.equal(null);
    });
  });

  describe('how many memories one check follows', () => {
    const soon = () => Date.now() + 60_000;
    const reader = { orgId: ORG, userId: 'bob', sessionId: 's' } as const;
    const names = (n: number, of: string) => Array.from({ length: n }, (_, i) => `${of}${String(i)}`);
    /** Bob's own memory `first` carries `carried` others of his; the ids each read asked for. */
    const world = (carried: string[]) => {
      const waves: number[] = [];
      const byIds = async (_orgId: string, ids: readonly string[]) => {
        waves.push(ids.length);
        return ids.map((memoryId) => ({ memoryId, ownerId: 'bob', sessionId: null, agentKey: null, label: holding(memoryId === 'first' ? carried : []) }));
      };
      return { waves, service: new SharedCitationService(null, undefined, { memories: { byIds }, sessions: { findStreamAccess: async () => null } } as never) };
    };

    it('as many as the limit, asked for at once or carried by one', async () => {
      const all = world([]);
      expect((await all.service.heldSources(reader, names(MAX_LABEL_MEMORIES, 'm'), soon())).size).to.equal(MAX_LABEL_MEMORIES);
      const one = world(names(MAX_LABEL_MEMORIES - 1, 'm'));
      expect((await one.service.heldSources(reader, ['first'], soon())).get('first')).to.deep.equal([]);
      expect(one.waves).to.deep.equal([1, MAX_LABEL_MEMORIES - 1]);
    });

    it('one more is not followed, nor read', async () => {
      for (const [ids, carried, read] of [[names(MAX_LABEL_MEMORIES + 1, 'm'), [], []], [['first'], names(MAX_LABEL_MEMORIES, 'm'), [1]]] as const) {
        const { waves, service } = world([...carried]);
        const refused = await service.heldSources(reader, [...ids], soon()).then(() => 'answered', (error: Error) => error.message);
        expect(refused).to.equal('too_deep');
        expect(waves).to.deep.equal(read);
      }
    });
  });

  describe('passingAnswers, with the reader\'s own identity', () => {
    const bob: CitationViewer = {
      authorization: 'Bearer bob',
      orgId: ORG,
      userId: 'bob',
      sessionId: 'shared-session',
      surface: 'admission',
    };
    let records: InMemoryRecordReadAccess;
    let world: MemoryHolderFixture;
    const service = (logger?: HarnessLogger) => new SharedCitationService(records, logger, world.access);

    beforeEach(async () => {
      records = new InMemoryRecordReadAccess().grant('Bearer bob', 'r-open');
      world = new MemoryHolderFixture();
      await world.keep(ORG, 'm-private', 'alice', 'alice-private');
      await world.keep(ORG, 'm-here', 'alice', 'shared-session');
      await world.keep(ORG, 'm-nowhere', 'alice', null);
      await world.keep(ORG, 'm-bobs', 'bob', 'bob-private');
    });

    it('a reader added after the answer does not see one built on a memory from a conversation they cannot open', async () => {
      const passed = await service().passingAnswers(bob, [
        { id: 'run-private', label: holding(['m-private']) },
        { id: 'run-here', label: holding(['m-here']) },
        { id: 'run-plain', label: holding([], 'r-open') },
      ]);
      expect([...passed].sort()).to.deep.equal(['run-here', 'run-plain']);
    });

    it('an answer whose run looked the memory up is closed to them too; the one who asked still sees it', async () => {
      const looked = [
        event('x.pipeshub.citations.recorded', { callId: 'c1', skillLabels: [{ ...VECTOR.written.entry, skill: 'memory:m-private' }] }),
        event('x.pipeshub.answer.finalized', { label: { complete: true, sources: [] } }),
      ];
      const turns = [{ id: 'run-1', label: runLabel(looked, 'run-1') }];
      expect([...(await service().passingAnswers(bob, turns))]).to.deep.equal([]);
      const alice = { ...bob, authorization: 'Bearer alice', userId: 'alice' };
      expect([...(await service().passingAnswers(alice, turns))]).to.deep.equal(['run-1']);
    });

    it('passes once the reader may open the conversation the memory was learned in, and again stubs when they may not', async () => {
      const turns = [{ id: 'run-private', label: holding(['m-private']) }];
      world.opens('bob', 'alice-private');
      expect([...(await service().passingAnswers(bob, turns))]).to.deep.equal(['run-private']);
      const other = new MemoryHolderFixture();
      await other.keep(ORG, 'm-private', 'alice', 'alice-private');
      expect([...(await new SharedCitationService(records, undefined, other.access).passingAnswers(bob, turns))]).to.deep.equal([]);
    });

    it('a memory learned in no conversation passes for its author alone', async () => {
      const turns = [{ id: 'run-nowhere', label: holding(['m-nowhere']) }];
      expect([...(await service().passingAnswers(bob, turns))]).to.deep.equal([]);
      const alice = { ...bob, authorization: 'Bearer alice', userId: 'alice' };
      expect([...(await service().passingAnswers(alice, turns))]).to.deep.equal(['run-nowhere']);
    });

    it('the memory\'s author passes; another person\'s answer that used it is checked like any other', async () => {
      const passed = await service().passingAnswers(bob, [{ id: 'run-of-bobs', label: holding(['m-bobs']) }]);
      expect([...passed]).to.deep.equal(['run-of-bobs']);
    });

    it("a recalled passage's reference (memory v2 B2) is no kept memory: another reader never sees the answer, by design", async () => {
      const passage = `passage:sha256:${'a'.repeat(64)}:0-120`;
      const events = [
        event('x.pipeshub.answer.finalized', { label: { complete: true, sources: [], integrity: 'first_party' } }),
        event('x.pipeshub.citations.recorded', { skillLabels: [{ skill: `memory:${passage}`, label: { complete: true, sources: [] } }] }),
      ];
      const label = runLabel(events, 'run-1');
      expect(label?.memories).to.deep.equal([passage]);
      expect(parseTurnLabel(label)).to.deep.equal(label);
      const passed = await service().passingAnswers(bob, [{ id: 'run-recalled', label: label as TurnLabel }]);
      expect([...passed]).to.deep.equal([]);
    });

    it('an erased memory never passes, even for a reader who could open where it was learned', async () => {
      const turns = [{ id: 'run-here', label: holding(['m-here']) }];
      expect([...(await service().passingAnswers(bob, turns))]).to.deep.equal(['run-here']);
      await world.erase(ORG, 'm-here');
      expect([...(await service().passingAnswers(bob, turns))]).to.deep.equal([]);
    });

    it('tells its caller when a check could not be made, and never for an answer that simply does not pass', async () => {
      let isTold = false;
      const told = async (viewer: CitationViewer, turns: Parameters<SharedCitationService['passingAnswers']>[1], by = service()) => {
        isTold = false;
        await by.passingAnswers(viewer, turns, () => {
          isTold = true;
        });
        return isTold;
      };
      const plain = [{ id: 'run-plain', label: holding([], 'r-closed') }];
      const held = [{ id: 'run-private', label: holding(['m-private']) }];
      expect(await told(bob, plain)).to.equal(false);
      expect(await told(bob, held)).to.equal(false);
      expect(await told({ ...bob, authorization: undefined }, plain), 'no credential').to.equal(true);
      expect(await told(bob, held, new SharedCitationService(records)), 'no memory store').to.equal(true);
    });

    it('a memory\'s own record sources must pass for the reader', async () => {
      await world.keep(ORG, 'm-secret', 'alice', 'shared-session', holding([], 'r-closed'));
      const passed = await service().passingAnswers(bob, [{ id: 'run-secret', label: holding(['m-secret']) }]);
      expect([...passed]).to.deep.equal([]);
    });

    it('a memory carried by another memory\'s label is checked too', async () => {
      await world.keep(ORG, 'm-restated', 'alice', 'shared-session', holding(['m-private']));
      const turns = [{ id: 'run-restated', label: holding(['m-restated']) }];
      expect([...(await service().passingAnswers(bob, turns))]).to.deep.equal([]);
      world.opens('bob', 'alice-private');
      expect([...(await service().passingAnswers(bob, turns))]).to.deep.equal(['run-restated']);
    });

    it('fails closed: a store that does not answer, no holder access, or no identity stubs every answer that names a memory', async () => {
      const turns = [
        { id: 'run-here', label: holding(['m-here']) },
        { id: 'run-plain', label: holding([], 'r-open') },
      ];
      const failing = new MemoryHolderFixture();
      failing.failing = true;
      for (const [reason, holders, viewer] of [
        ['RangeError', failing.access, bob],
        ['not_configured', null, bob],
        ['no_identity', world.access, { ...bob, userId: undefined }],
      ] as const) {
        const { logger, lines } = recording();
        const checked = new SharedCitationService(records, logger, holders);
        expect([...(await checked.passingAnswers(viewer, turns))], reason).to.deep.equal(['run-plain']);
        const warned = lines.filter(([level]) => level === 'warn');
        expect(warned, reason).to.have.length(1);
        expect(warned[0]![1]).to.equal('memory_holders.check_failed');
        expect(warned[0]![2]).to.include({ reason, choice: 'stub_turns' });
      }
    });

    it('nothing is remembered between checks; no memory, session or record id reaches a log line', async () => {
      const { logger, lines } = recording();
      const turns = [{ id: 'run-private', label: holding(['m-private']) }];
      expect([...(await service(logger).passingAnswers(bob, turns))]).to.deep.equal([]);
      world.opens('bob', 'alice-private');
      expect([...(await service(logger).passingAnswers(bob, turns))]).to.deep.equal(['run-private']);
      const checked = lines.filter(([, message]) => message === 'memory_holders.checked');
      expect(checked.map(([, , meta]) => meta['stubbed'])).to.deep.equal([1, 0]);
      expect(JSON.stringify(lines)).to.not.match(/m-private|alice-private|run-private/);
    });

    it('an answer naming no memory asks the memory store nothing', async () => {
      world.failing = true;
      const passed = await service().passingAnswers(bob, [{ id: 'run-plain', label: holding([], 'r-open') }]);
      expect([...passed]).to.deep.equal(['run-plain']);
    });
  });

  describe('what a reader is shown in place of a failing answer', () => {
    it('the fork stub and the history stub carry no text, count or hint of memory; the actor keeps their own answer', () => {
      const messages = [
        { messageType: 'user_query', content: 'ALICE question', fields: {} },
        { messageType: 'bot_response', content: 'ALICE answer from memory', fields: {}, label: holding(['m-private']) },
        { messageType: 'user_query', senderId: 'bob', content: 'BOB question', fields: {} },
        { messageType: 'bot_response', senderId: 'bob', content: 'BOB answer', fields: {}, label: holding(['m-bobs']) },
      ];
      const bobsCopy = forkTranscript(messages as never, 'bob', 'alice', new Set());
      const dump = JSON.stringify(bobsCopy);
      expect(dump).to.not.include('ALICE');
      expect(dump).to.not.match(/memor|hidden \d|\d+ hidden/i);
      expect(bobsCopy.filter((m) => !m.foreignTurn).map((m) => m.content)).to.deep.equal(['BOB question', 'BOB answer']);
      expect(FOREIGN_TURN_STUB).to.not.match(/memor|\d/i);
    });
  });
});
