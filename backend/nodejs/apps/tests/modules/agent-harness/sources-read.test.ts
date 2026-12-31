/**
 * What a durable run's tools read, cited or not, goes on its answer (`sourcesRead`), from the records each tool call
 * added to the citation state (`x.pipeshub.citations.recorded`) and its children's. The reader check shows another
 * person's answer only while every one is readable to them; an answer that states a search result without citing it is
 * judged by the record all the same.
 */
import { expect } from 'chai';
import { setConversationRepository } from '../../../src/libs/repositories/conversation';
import { ExecutionService } from '../../../src/modules/agent-harness/application/execution-service';
import { JournalService } from '../../../src/modules/agent-harness/application/journal-service';
import { HarnessRun, journalStreamId, RunTransition } from '../../../src/modules/agent-harness/domain/execution';
import { JournalEvent, JournalEventInput } from '../../../src/modules/agent-harness/domain/journal';
import {
  MAX_SOURCES_READ,
  namesARead,
  parseSourcesRead,
  readAsAgent,
  readByAsker,
  sourcesReadOfRun,
  withAllNamed,
  withCallsCounted,
  readNothingOf,
  type SourcesRead,
} from '../../../src/modules/agent-harness/domain/sources-read';
import { ExecutionStore } from '../../../src/modules/agent-harness/ports/execution-store';
import { RunTranscript } from '../../../src/modules/agent-harness/ports/conversation-writer';
import {
  newReadable,
  redactMessagesFor,
  sourcesGivenBy,
  viewerOf,
  type ViewerMessage,
} from '../../../src/modules/enterprise_search/utils/viewer-redaction';
import { readJournal } from '../../contracts/support/durable';
import { contractClock, createContractHarness, DURABLE_CAPABILITIES } from './support/execution-store-contract';
import { inMemoryBackend } from './support/in-memory-backend';
import { testCipher } from './support/data-protection';
import { HARNESS_ENABLED } from './support/rollout';
import { workerEvent } from './support/journal-fixtures';
import { answersWithoutLabels } from '../enterprise_search/helpers/unlabelled-store';

const PRIVATE = 'rec-private-plan';
const recorded = (runId: string, data: Record<string, unknown>) =>
  ({ type: 'x.pipeshub.citations.recorded', runId, data }) as Pick<JournalEvent, 'type' | 'runId' | 'data'>;

describe('sourcesRead: what a durable run read', () => {
  describe('from its journal (pure)', () => {
    it('names the records, blocks, tool records and surfaced ids its calls recorded; web results name nothing', () => {
      const events = [
        recorded('run-1', {
          callId: 'c1',
          records: { v1: { id: PRIVATE }, v2: null },
          finalResults: [
            { metadata: { recordId: PRIVATE } },
            { metadata: { recordId: 'https://x', origin: 'WEB_SEARCH' } },
          ],
        }),
        recorded('run-1', { callId: 'c2', toolRecords: [{ record_id: 'rec-b' }], knownRecordIds: ['rec-c'] }),
        recorded('run-2', { callId: 'c3', records: { v9: { id: 'someone-elses' } } }),
        { type: 'tool.outcome', runId: 'run-1', data: { callId: 'c1' } } as never,
      ];
      expect(sourcesReadOfRun(events, 'run-1')).to.deep.equal({ recordIds: ['rec-b', 'rec-c', PRIVATE], complete: true });
      expect(sourcesReadOfRun([], 'run-1')).to.equal(undefined);
    });

    it("a chat message leaves it incomplete and is never listed: its access is its conversation's, not a record's", () => {
      for (const sourceKind of ['chat', ' Chat ']) {
        const chat = { metadata: { recordId: 'chat-1', sourceKind } };
        expect(sourcesReadOfRun([recorded('r', { records: { v1: { id: PRIVATE } }, finalResults: [chat] })], 'r')).to.deep.equal({
          recordIds: [PRIVATE],
          complete: false,
        });
        expect(sourcesReadOfRun([recorded('r', { toolRecords: [chat] })], 'r')).to.deep.equal({ recordIds: [], complete: false });
      }
    });

    it('lists the records a call only counted, until a call or a child reads one of them', () => {
      const count = (...ids: string[]) => ({
        knownRecordIds: ids,
        skillLabels: [{ skill: 'harness/counted', label: { complete: true, sources: ids.map((recordId) => ({ kind: 'indexed', recordId })), unnamedReads: false } }],
      });
      const events = [recorded('r', { ...count('a', 'b'), knownRecordIds: ['a', 'b', 'c'] })];
      const read = { recordIds: ['a', 'b', 'c'], complete: true, counted: ['a', 'b'] };
      expect(sourcesReadOfRun(events, 'r')).to.deep.equal(read);
      expect(parseSourcesRead(read)).to.deep.equal(read);
      // A server that does not know the entry takes it for any other label: its records are read.
      const unknown = JSON.parse(JSON.stringify(events).replace('harness/counted', 'harness/not-known-here'));
      expect(sourcesReadOfRun(unknown, 'r')).to.deep.equal({ recordIds: ['a', 'b', 'c'], complete: true });
      const later = [...events, recorded('r', { records: { v: { id: 'a' } } })];
      expect(sourcesReadOfRun(later, 'r')).to.deep.equal({ ...read, counted: ['b'] });
      expect(sourcesReadOfRun([...later].reverse(), 'r')).to.deep.equal({ ...read, counted: ['b'] });
      const child = { recordIds: ['b', 'd'], complete: true, counted: ['d'] };
      expect(sourcesReadOfRun(later, 'r', [child])).to.deep.equal({ recordIds: ['a', 'b', 'c', 'd'], complete: true, counted: ['d'] });
      for (const counted of ['a', ['a', 1], [''], null]) expect(parseSourcesRead({ ...read, counted })).to.not.have.property('counted');
      expect(parseSourcesRead({ ...read, complete: false })).to.not.have.property('counted');
    });

    it('lists apart what the figures of a call rest on, until a call or a child reads or counts one of them', () => {
      const entry = (skill: string, ...ids: string[]) => ({ skill, label: { complete: true, sources: ids.map((recordId) => ({ kind: 'indexed', recordId })), unnamedReads: false } });
      const events = [recorded('r', { knownRecordIds: ['c'], skillLabels: [entry('harness/tallied', 'a', 'b')] })];
      const read = { recordIds: ['a', 'b', 'c'], complete: true, tallied: ['a', 'b'] };
      expect(sourcesReadOfRun(events, 'r')).to.deep.equal(read);
      expect(parseSourcesRead(read)).to.deep.equal(read);
      expect(readByAsker(read)).to.deep.equal(['c']);
      // Said of a list that is not whole as well: what it names stays no more than that.
      expect(parseSourcesRead({ ...read, complete: false })).to.deep.equal({ ...read, complete: false });
      // A server that does not know the entry takes it for any other label: its records count for everyone.
      const unknown = JSON.parse(JSON.stringify(events).replace('harness/tallied', 'harness/not-known-here'));
      expect(sourcesReadOfRun(unknown, 'r')).to.deep.equal({ recordIds: ['a', 'b', 'c'], complete: true, told: ['a', 'b'] });
      for (const more of [{ records: { v: { id: 'a' } } }, { knownRecordIds: ['a'] }]) {
        expect(sourcesReadOfRun([...events, recorded('r', more)], 'r')).to.deep.equal({ ...read, tallied: ['b'] });
        expect(sourcesReadOfRun([recorded('r', more), ...events], 'r')).to.deep.equal({ ...read, tallied: ['b'] });
      }
      const counts = recorded('r', { knownRecordIds: ['a'], skillLabels: [entry('harness/counted', 'a')] });
      expect(sourcesReadOfRun([...events, counts], 'r')).to.deep.equal({ ...read, counted: ['a'], tallied: ['b'] });
      expect(sourcesReadOfRun(events, 'r', [{ recordIds: ['b', 'd'], complete: true, tallied: ['d'] }])).to.deep.equal({
        recordIds: ['a', 'b', 'c', 'd'], complete: true, tallied: ['a', 'd'],
      });
      // One that says it is not whole, or can't be read, leaves the list open.
      for (const label of [{ complete: false, sources: [] }, null, { complete: true }])
        expect(sourcesReadOfRun([recorded('r', { skillLabels: [{ skill: 'harness/tallied', label }] })], 'r')).to.deep.include({ complete: false });
      for (const tallied of ['a', ['a', 1], [''], null]) expect(parseSourcesRead({ ...read, tallied })).to.not.have.property('tallied');
    });

    it('a list with more figures than it can hold keeps what the run read, and none of what it only tallied', () => {
      const ids = (n: number) => Array.from({ length: n }, (_, i) => `r${String(i).padStart(5, '0')}`);
      const tallies = (n: number) => recorded('r', { skillLabels: [{ skill: 'harness/tallied', label: { complete: true, sources: ids(n).map((recordId) => ({ kind: 'indexed', recordId })), unnamedReads: false } }] });
      const reads = recorded('r', { knownRecordIds: ['z'] });
      expect(sourcesReadOfRun([tallies(MAX_SOURCES_READ), reads], 'r')).to.deep.equal({ recordIds: ['z'], complete: false });
      expect(sourcesReadOfRun([tallies(MAX_SOURCES_READ - 1), reads], 'r')).to.deep.include({ complete: true });
    });

    it('an item naming no record, a child nobody could read or too many ids leave it incomplete', () => {
      expect(sourcesReadOfRun([recorded('r', { finalResults: [{ content: 'text' }] })], 'r')).to.deep.equal({ recordIds: [], complete: false });
      // How a worker says a call showed something no id can name.
      expect(sourcesReadOfRun([recorded('r', { knownRecordIds: ['', 'rec-a'] })], 'r')).to.deep.equal({ recordIds: ['rec-a'], complete: false });
      expect(sourcesReadOfRun([], 'r', [null])).to.deep.equal({ recordIds: [], complete: false });
      expect(sourcesReadOfRun([], 'r', [{ recordIds: ['c'], complete: true }, undefined])).to.deep.equal({ recordIds: ['c'], complete: true });
      const many = Array.from({ length: MAX_SOURCES_READ + 1 }, (_, i) => `r${String(i).padStart(5, '0')}`);
      const read = sourcesReadOfRun([recorded('r', { knownRecordIds: many })], 'r');
      expect(read?.recordIds).to.have.length(MAX_SOURCES_READ);
      expect(read?.complete).to.equal(false);
    });

    describe('what earlier turns told it', () => {
      const label = (...ids: string[]) => ({ complete: true, sources: ids.map((recordId) => ({ kind: 'indexed', recordId })), unnamedReads: false });
      const given = (...labels: unknown[]) =>
        ({
          type: 'x.pipeshub.memory.recalled',
          runId: 'r',
          data: { entries: labels.map((l, i) => ({ memoryId: `m${i}`, scope: 'user', kind: 'fact', label: l })), chars: 1, truncated: false },
        }) as Pick<JournalEvent, 'type' | 'runId' | 'data'>;
      const found = (...labels: unknown[]) => recorded('r', { callId: 'c1', skillLabels: labels.map((l, i) => ({ skill: `memory:m${i}`, label: l })) });

      for (const [how, told] of [['given', given], ['looked up', found]] as const) {
        it(`a memory it was ${how} counts with the records it was learned from`, () => {
          expect(sourcesReadOfRun([told(label(PRIVATE), label('rec-b'))], 'r')).to.deep.equal({
            recordIds: ['rec-b', PRIVATE],
            complete: true,
            told: ['rec-b', PRIVATE],
          });
          // One a person typed, or that a turn learned without reading anything, adds nothing.
          expect(sourcesReadOfRun([told(label())], 'r')).to.equal(undefined);
        });

        it(`one learned from nothing that it was ${how} leaves what the run read as it was`, () => {
          const own = recorded('r', { callId: 'c0', knownRecordIds: ['rec-own'] });
          expect(sourcesReadOfRun([own, told(label())], 'r')).to.deep.equal({ recordIds: ['rec-own'], complete: true });
        });

        it(`a memory it was ${how} whose sources are not known leaves it incomplete`, () => {
          const live = { complete: true, sources: [{ kind: 'live', connector: 'DRIVE', externalRecordId: 'f' }] };
          for (const unknown of [{ complete: false, sources: [] }, null, undefined, { sources: 'x' }, live])
            expect(sourcesReadOfRun([told(label(PRIVATE), unknown)], 'r')).to.deep.equal({ recordIds: [PRIVATE], complete: false, told: [PRIVATE] });
        });

        it(`a memory it was ${how} that may rest on reads it does not name leaves it incomplete`, () => {
          for (const unnamedReads of [true, undefined]) {
            expect(sourcesReadOfRun([told({ ...label(), unnamedReads })], 'r')).to.deep.equal({ recordIds: [], complete: false });
            expect(sourcesReadOfRun([told({ ...label(PRIVATE), unnamedReads })], 'r')).to.deep.equal({ recordIds: [PRIVATE], complete: false, told: [PRIVATE] });
          }
        });
      }

      it('a memory beside the entry a worker leaves for what it could not name: its records are listed, the list stays incomplete', () => {
        const cut = recorded('r', { callId: 'c2', toolRecords: [{ id: 'rec-a', trimmed: true }, { trimmed: true }] });
        for (const told of [given, found])
          expect(sourcesReadOfRun([told(label(PRIVATE)), cut], 'r')).to.deep.equal({ recordIds: ['rec-a', PRIVATE].sort(), complete: false, told: [PRIVATE] });
        // The entry alone, with nothing else named, is never "read nothing".
        expect(sourcesReadOfRun([given(label()), recorded('r', { toolRecords: [{ trimmed: true }] })], 'r')).to.deep.equal({ recordIds: [], complete: false });
      });

      it('a memory in doubt stays in doubt whatever else the run says: its calls counted, all that reached its answer listed', () => {
        const doubtful = { ...label(), unnamedReads: true };
        const said = (skill: string, l: object) => recorded('r', { skillLabels: [{ skill, label: l }] });
        const finalized = { type: 'x.pipeshub.answer.finalized', runId: 'r', data: {} } as Pick<JournalEvent, 'type' | 'runId' | 'data'>;
        for (const told of [given, found]) {
          const events = [said('harness/marks_unnamed/a1', label()), told(doubtful), said('harness/answer_sources', label()), finalized].map((e, i) => ({
            ...e,
            seq: i + 1,
            attemptId: 'a1',
            writer: 'worker' as const,
          }));
          const read = sourcesReadOfRun(events, 'r');
          expect(read).to.deep.equal({ recordIds: [], complete: false });
          const listed = withAllNamed(read, { recordIds: [], complete: true }, events as unknown as Parameters<typeof withAllNamed>[2], 'r');
          expect(listed).to.not.have.property('allNamed');
          expect(withCallsCounted(listed, { complete: true }, events, 'r')).to.deep.include({ complete: false });
          expect(namesARead(events)).to.equal(true);
        }
      });

      it('a memory in no doubt does not hide that the worker left something out, and what is learned then is only looked up', () => {
        const left = recorded('r', { skillLabels: [{ skill: 'harness/call_read/c1', label: { ...label(), unnamedReads: true } }] });
        expect(sourcesReadOfRun([given(label()), left], 'r')).to.deep.equal({ recordIds: [], complete: false });
        expect(namesARead([given(label()), left])).to.equal(true);
        expect(namesARead([given(label())])).to.equal(false);
      });

      it("another run's memories are not its own, and an unreadable list is not known", () => {
        expect(sourcesReadOfRun([{ ...given(label(PRIVATE)), runId: 'other' }], 'r')).to.equal(undefined);
        expect(sourcesReadOfRun([{ ...given(), data: {} }], 'r')).to.deep.equal({ recordIds: [], complete: false });
      });

      it('they do not change whom the run read as', () => {
        const asAgent = recorded('r', { records: { v1: { id: 'a' } }, asAgent: true });
        expect(sourcesReadOfRun([given(label('m')), asAgent], 'r')).to.deep.equal({
          recordIds: ['a', 'm'],
          complete: true,
          asAgent: true,
          told: ['m'],
        });
        expect(sourcesReadOfRun([given(label('m'))], 'r')).to.deep.equal({ recordIds: ['m'], complete: true, told: ['m'] });
      });

      it('nor when only a sub-agent was given them, and they are never what the agent read', () => {
        const asAgent = recorded('r', { records: { v1: { id: 'a' } }, asAgent: true });
        const child = sourcesReadOfRun([given(label('m'))], 'r');
        const read = sourcesReadOfRun([asAgent], 'r', [child]);
        expect(read).to.deep.equal({ recordIds: ['a', 'm'], complete: true, asAgent: true, told: ['m'] });
        expect([...(readAsAgent(parseSourcesRead(read)) ?? [])]).to.deep.equal(['a']);
        // Nor when the agent only counted a record.
        const counted = recorded('r', { knownRecordIds: ['a'], skillLabels: [{ skill: 'harness/counted', label: { complete: true, sources: [{ kind: 'indexed', recordId: 'a' }], unnamedReads: false } }], asAgent: true });
        const ofAgent = { recordIds: ['a', 'm'], complete: true, asAgent: true, told: ['m'], counted: ['a'] };
        expect(sourcesReadOfRun([counted], 'r', [child])).to.deep.equal(ofAgent);
        expect(sourcesReadOfRun([given(label('m'))], 'r', [sourcesReadOfRun([counted], 'r')])).to.deep.equal(ofAgent);
        // Counted as the person, a record is no agent's.
        for (const [first, second] of [[true, false], [false, true]]) {
          const parts = [first, second].map((agent, i) => ({ recordIds: [`c${i}`], complete: true, counted: [`c${i}`], ...(agent && { asAgent: true }) }));
          expect(sourcesReadOfRun([], 'r', parts)).to.deep.equal({ recordIds: ['c0', 'c1'], complete: true, counted: ['c0', 'c1'] });
        }
        // One the run read as the agent too is the agent's.
        expect(sourcesReadOfRun([given(label('a')), asAgent], 'r', [child])).to.deep.equal(read);
        // A sub-agent that read as the person still counts for them.
        expect(sourcesReadOfRun([asAgent], 'r', [{ recordIds: ['c', 'm'], complete: true, told: ['m'] }])).to.deep.equal({
          recordIds: ['a', 'c', 'm'],
          complete: true,
          told: ['m'],
        });
      });
    });

    it('a run that named no record read none only where its journal can say so', () => {
      const event = (type: string, data: Record<string, unknown> = {}, runId = 'r') => ({ type, runId, data }) as never;
      const none = { recordIds: [], complete: true };
      const call = event('tool.intent', { invocationId: 't1.0' });
      const other = event('tool.intent', { invocationId: 't1.1' });
      const web = (callId?: string) => recorded('r', { webRecords: [], ...(callId !== undefined && { callId }) });
      const ended = (complete?: boolean) =>
        event('x.pipeshub.answer.finalized', complete === undefined ? {} : { label: { complete, sources: [] } });
      expect(readNothingOf([ended()], 'r')).to.deep.equal(none);
      expect(readNothingOf([call, web('call-1'), ended(false)], 'r')).to.deep.equal(none);
      expect(readNothingOf([call, other, web('call-1'), web('call-2'), ended(false)], 'r')).to.deep.equal(none);
      // One call's record says nothing of the call beside it, nor of one it names twice.
      expect(readNothingOf([call, other, web('call-1'), web('call-1'), ended(false)], 'r')).to.equal(undefined);
      expect(readNothingOf([call, other, web('call-1'), ended(true)], 'r')).to.deep.equal(none);
      // What a message brought is no call's.
      expect(readNothingOf([call, web(), ended(false)], 'r')).to.equal(undefined);
      expect(readNothingOf([call, ended(true)], 'r')).to.deep.equal(none);
      expect(readNothingOf([call, ended(false)], 'r')).to.equal(undefined);
      expect(readNothingOf([call, ended()], 'r')).to.equal(undefined);
      // Another run's record says nothing of this one.
      expect(readNothingOf([call, recorded('other', {}), ended(false)], 'r')).to.equal(undefined);
    });

    it('a connector call that failed leaves it incomplete, whoever made it; one that was refused does not', () => {
      const failed = (rule: string, runId = 'r') =>
        ({ type: 'x.pipeshub.provenance.recorded', runId, data: { invocationId: 'i1', rule } }) as Pick<JournalEvent, 'type' | 'runId' | 'data'>;
      const read = recorded('r', { records: { v1: { id: 'rec-b' } } });
      expect(sourcesReadOfRun([read, failed('connector_failed')], 'r')).to.deep.equal({ recordIds: ['rec-b'], complete: false });
      expect(sourcesReadOfRun([failed('connector_failed')], 'r')).to.deep.equal({ recordIds: [], complete: false });
      expect(sourcesReadOfRun([read], 'r', [sourcesReadOfRun([failed('connector_failed', 'child')], 'child')])).to.deep.equal({ recordIds: ['rec-b'], complete: false });
      // A refused call is recorded by its own rule, another run's says nothing here.
      expect(sourcesReadOfRun([read, failed('connector_refused'), failed('connector_failed', 'other')], 'r')).to.deep.equal({ recordIds: ['rec-b'], complete: true });
    });

    it("the worker's own word that not all it read is named leaves it incomplete; a skill that can't say does not", () => {
      const said = (skill: string, unnamedReads: boolean) =>
        sourcesReadOfRun([recorded('r', { skillLabels: [{ skill, label: { complete: true, sources: [{ kind: 'indexed', recordId: 'rec-b' }], unnamedReads } }] })], 'r');
      expect(said('harness/call_read/c1', true)).to.deep.equal({ recordIds: ['rec-b'], complete: false, told: ['rec-b'] });
      expect(said('harness/call_read/c1', false)).to.deep.equal({ recordIds: ['rec-b'], complete: true, told: ['rec-b'] });
      expect(said('weekly report', true)).to.deep.equal({ recordIds: ['rec-b'], complete: true, told: ['rec-b'] });
    });

    describe('held against what its calls used (withCallsCounted)', () => {
      const answer = recorded('r', {});
      const events = [{ ...answer, type: 'x.pipeshub.answer.finalized' }];
      const BOTH = { recordIds: ['rec-b'], complete: true };

      it('is whole only where the label is, or the worker listed all of it', () => {
        expect(withCallsCounted(BOTH, { complete: true }, events, 'r')).to.deep.equal({ ...BOTH, callsCounted: true });
        expect(withCallsCounted(BOTH, { complete: false }, events, 'r')).to.deep.equal({ ...BOTH, complete: false, callsCounted: true });
        const listed = { ...BOTH, allNamed: true as const };
        expect(withCallsCounted(listed, { complete: false }, events, 'r')).to.deep.equal({ ...listed, callsCounted: true });
        expect(withCallsCounted({ ...BOTH, complete: false }, { complete: true }, events, 'r')).to.deep.equal({ ...BOTH, complete: false, callsCounted: true });
      });

      it('says nothing of a run that wrote no answer, or kept no list', () => {
        expect(withCallsCounted(BOTH, { complete: false }, [answer], 'r')).to.deep.equal(BOTH);
        expect(withCallsCounted(undefined, { complete: true }, events, 'r')).to.equal(undefined);
      });
    });

    it('the entry a worker leaves for what it could not name makes the list incomplete, whatever else is named', () => {
      const events = [recorded('r', { knownRecordIds: ['rec-a'], toolRecords: [{ trimmed: true }] }), recorded('r', { knownRecordIds: ['rec-b'] })];
      expect(sourcesReadOfRun(events, 'r')).to.deep.equal({ recordIds: ['rec-a', 'rec-b'], complete: false });
    });

    it('says the run read as the agent only when every record was: one read as the person counts for them', () => {
      const asAgent = recorded('r', { records: { v1: { id: 'a' } }, asAgent: true });
      expect(sourcesReadOfRun([asAgent], 'r')).to.deep.equal({ recordIds: ['a'], complete: true, asAgent: true });
      expect(sourcesReadOfRun([asAgent, recorded('r', { knownRecordIds: ['b'] })], 'r')).to.deep.equal({ recordIds: ['a', 'b'], complete: true });
      expect(sourcesReadOfRun([asAgent], 'r', [{ recordIds: ['c'], complete: true }])).to.deep.equal({ recordIds: ['a', 'c'], complete: true });
      const stored = { recordIds: ['a'], complete: true, asAgent: true };
      expect(parseSourcesRead(stored)).to.deep.equal(stored);
      expect(parseSourcesRead({ ...stored, asAgent: 'yes' })).to.deep.equal({ recordIds: ['a'], complete: true });
    });

    describe('the list of all that reached an answer (withAllNamed)', () => {
      const GIVEN = { recordIds: ['b'], read: ['c'], complete: true };
      const READ = { recordIds: ['a'], complete: true };
      const list = (ids: string[], over: Record<string, unknown> = {}) => ({
        skill: 'harness/answer_sources',
        label: { complete: true, sources: ids.map((recordId) => ({ kind: 'indexed', recordId })), unnamedReads: false, ...over },
      });
      const at = (seq: number, type: string, data: Record<string, unknown>, attemptId = 'a1') => ({ type, runId: 'r', data, seq, attemptId, writer: 'worker' as const });
      const events = (entry: unknown, attemptId?: string) => [
        at(1, 'x.pipeshub.citations.recorded', { skillLabels: [entry] }, attemptId),
        at(2, 'x.pipeshub.answer.finalized', { label: { complete: false, sources: [] } }),
      ];

      it('counts when every record of it is one the answer names or was given', () => {
        expect(withAllNamed(READ, GIVEN, events(list(['a', 'b', 'c'])), 'r')).to.deep.equal({ ...READ, allNamed: true });
        expect(withAllNamed(undefined, GIVEN, events(list(['b'])), 'r')).to.deep.equal({ recordIds: [], complete: true, allNamed: true });
      });

      it('is no word otherwise', () => {
        for (const [why, over] of Object.entries({
          'a record neither names': events(list(['a', 'z'])),
          'another attempt': events(list(['a']), 'a0'),
          'not written with the answer': [...events(list(['a'])).slice(0, 1), at(9, 'x.pipeshub.answer.finalized', {})],
          'an answer after it': [...events(list(['a'])), at(3, 'x.pipeshub.answer.finalized', {})],
          'reads it says are left out': events(list(['a'], { unnamedReads: true })),
          'a list that does not say it': events({ ...list(['a']), label: { complete: true, sources: [] } }),
          'another entry': events({ ...list(['a']), skill: 'notes' }),
          'no answer': events(list(['a'])).slice(0, 1),
        }))
          expect(withAllNamed(READ, GIVEN, over, 'r'), why).to.deep.equal(READ);
        expect(withAllNamed(READ, undefined, events(list(['a'])), 'r')).to.deep.equal(READ);
        const cut = { recordIds: ['a'], complete: false };
        expect(withAllNamed(cut, GIVEN, events(list(['a'])), 'r')).to.deep.equal(cut);
      });

      it('is nothing the run read: it adds no record to its own list', () => {
        expect(sourcesReadOfRun(events(list(['a', 'b'])), 'r')).to.equal(undefined);
      });
    });

    it('reads a stored one back; a malformed one is never read as complete', () => {
      expect(parseSourcesRead({ recordIds: ['a'], complete: true })).to.deep.equal({ recordIds: ['a'], complete: true });
      expect(parseSourcesRead({ recordIds: ['a', 3], complete: true })).to.deep.equal({ recordIds: ['a'], complete: false });
      expect(parseSourcesRead({ recordIds: ['a'], complete: true, allNamed: true })).to.deep.equal({ recordIds: ['a'], complete: true, allNamed: true });
      expect(parseSourcesRead({ recordIds: ['a', 3], complete: true, allNamed: true })).to.deep.equal({ recordIds: ['a'], complete: false });
      expect(parseSourcesRead({ recordIds: ['a'] })).to.deep.equal({ recordIds: ['a'], complete: false });
      expect(parseSourcesRead({})).to.equal(undefined);
      expect(parseSourcesRead('x')).to.equal(undefined);
    });
  });

  describe('on the answer a run that ends writes', () => {
    const RUN_ID = 'run-sources-read';
    const WORKER = { workerId: 'worker-a', attemptId: 'attempt-1' };
    const asInput = (event: JournalEvent): JournalEventInput => ({
      type: event.type,
      schemaVersion: event.schemaVersion,
      critical: event.critical,
      visibility: event.visibility,
      ...(event.labels !== undefined ? { labels: event.labels } : {}),
      ...(event.data !== undefined ? { data: event.data } : {}),
    });

    /**
     * The recorded scenario's worker events in one commit that ends the run, after `extra`. Its answer's label is whole
     * unless `named` is false, as the scenario has it. `child`: a child run's events. `failed`: these events and a
     * failure in place of the scenario's.
     */
    async function ending(
      extra: JournalEventInput[],
      child?: JournalEventInput[],
      named = true,
      failed?: JournalEventInput[],
      errorType = 'kernel_error',
      recorded = 'agent_quick_tool_call',
    ): Promise<RunTranscript> {
      const clock = contractClock();
      const backend = inMemoryBackend(clock);
      const h = createContractHarness(backend, clock);
      h.setRollout({ ...HARNESS_ENABLED, harnessMajor: 2 });
      const transcripts: RunTranscript[] = [];
      const store = new Proxy(backend.executionStore, {
        get: (target, property, receiver) =>
          property === 'commit'
            ? (...args: Parameters<ExecutionStore['commit']>) => {
                if (args[2] !== undefined) transcripts.push(args[2]);
                return target.commit(...args);
              }
            : (Reflect.get(target, property, receiver) as unknown),
      }) as ExecutionStore;
      const service = new ExecutionService({
        store,
        journal: backend.journal,
        journals: new JournalService(backend.payloads, testCipher()),
        capabilities: DURABLE_CAPABILITIES,
      });
      const scenario = readJournal(recorded);
      const admitted = await h.admit(
        { input: { query: scenario.query, recordIds: [], filters: {}, attachments: [], model: { chatMode: 'auto' } } },
        RUN_ID,
      );
      const run: HarnessRun = (await service.claim({ orgId: admitted.run.orgId, runId: RUN_ID, ...WORKER, leaseDurationMs: 60_000 })).run;
      if (child !== undefined) {
        const write = (streamId: string, runId: string, events: JournalEventInput[]) =>
          backend.journal.append({ orgId: run.orgId, sessionId: run.sessionId, streamId, runId, writer: 'worker', events });
        await write(run.sessionId, RUN_ID, [workerEvent('child.spawned', { childRunId: 'child-1' })]);
        await write('child-1', 'child-1', child);
      }
      const worker = scenario.events
        .filter((event) => event.writer === 'worker')
        .map(asInput)
        .map((event) =>
          named && event.type === 'x.pipeshub.answer.finalized' ? { ...event, data: { ...event.data, label: { complete: true, sources: [] } } } : event,
        );
      const transition: RunTransition =
        failed === undefined
          ? { status: 'completed', outcome: 'answer' }
          : { status: 'failed', errorType };
      const journals = new JournalService(backend.payloads, testCipher());
      const queued = (failed ?? []).filter((event) => event.type === 'input.queued' || event.type === 'x.pipeshub.history.labelled');
      if (queued.length > 0)
        await backend.journal.append(
          await journals.prepare({ orgId: run.orgId, sessionId: run.sessionId, streamId: journalStreamId(run), runId: RUN_ID, writer: 'node', events: queued }),
        );
      await service.commit({
          commandId: 'commit-0',
          orgId: run.orgId,
          runId: RUN_ID,
          ...WORKER,
          fence: run.fence,
          events: [...extra, ...(failed?.filter((event) => !queued.includes(event)) ?? worker)],
          legacyEvents: [],
          outbox: [],
          transition,
        });
      expect(transcripts).to.have.length(1);
      const [kept] = transcripts;
      const read = kept?.kind === 'answer' ? parseSourcesRead(kept.completion.sourcesRead) : undefined;
      expect(await service.memoryReached(run.orgId, RUN_ID), 'as its journal says later').to.equal(
        // A run that can't say what it read keeps no list to say it.
        read === undefined ? extra.some((event) => event.type === 'x.pipeshub.memory.recalled') : read.memories === true,
      );
      expect(await service.memoryReached(run.orgId, 'run-of-an-ordinary-chat'), 'not a run of this service').to.equal(false);
      const emptied = Object.assign(Object.create(service) as ExecutionService, { runEvents: async () => [] });
      expect(await emptied.memoryReached(run.orgId, RUN_ID), 'a run whose journal is gone').to.equal(true);
      return transcripts[0]!;
    }

    it("an uncited answer carries the record its search returned", async () => {
      const transcript = await ending([
        {
          type: 'x.pipeshub.citations.recorded',
          schemaVersion: 1,
          critical: false,
          visibility: 'owner',
          data: { callId: 'call-search', records: { v1: { id: PRIVATE, record_name: 'plan.md' } } },
        },
      ]);
      expect(transcript.kind).to.equal('answer');
      if (transcript.kind !== 'answer') return;
      expect(transcript.completion.sourcesRead).to.deep.equal({ recordIds: [PRIVATE], complete: true, callsCounted: true, memories: false });
    });

    it('an answer keeps which records its run only counted', async () => {
      const label = { complete: true, sources: [{ kind: 'indexed', recordId: 'rec-counted' }], unnamedReads: false };
      const data = { callId: 'call-count', knownRecordIds: [PRIVATE, 'rec-counted'], skillLabels: [{ skill: 'harness/counted', label }] };
      const transcript = await ending([workerEvent('x.pipeshub.citations.recorded', data, { critical: false })]);
      if (transcript.kind !== 'answer') throw new Error('expected an answer');
      expect(transcript.completion.sourcesRead).to.deep.equal({
        recordIds: ['rec-counted', PRIVATE], complete: true, callsCounted: true, memories: false, counted: ['rec-counted'],
      });
    });

    it('an answer beside a call that names nothing, or that failed, does not say it named all it read', async () => {
      const search = workerEvent('x.pipeshub.citations.recorded', { callId: 'call-search', records: { v1: { id: PRIVATE } } }, { critical: false });
      const failed = workerEvent('x.pipeshub.provenance.recorded', { invocationId: 'i9', toolId: 'tracker@1/search', rule: 'connector_failed', provenance: { readers: 'public', integrity: 'first_party', sources: [] } }, { critical: false });
      const incomplete = { recordIds: [PRIVATE], complete: false, callsCounted: true, memories: false };
      for (const transcript of [await ending([search], undefined, false), await ending([search, failed]), await ending([failed, search])]) {
        if (transcript.kind !== 'answer') throw new Error('expected an answer');
        expect(transcript.completion.sourcesRead).to.deep.equal(incomplete);
        // Whoever goes by the answer's label alone is told the same.
        expect(transcript.label).to.include({ complete: false }).and.to.have.property('sources').that.is.empty;
      }
    });

    it("a website an engine's own shell read, or an older worker's failed call, leaves the answer's label unknown", async () => {
      const said = (unnamedReads: boolean) =>
        workerEvent('x.pipeshub.citations.recorded', { skillLabels: [{ skill: 'harness/call_read/websites', label: { complete: true, sources: [], unnamedReads } }] }, { critical: false });
      const older = workerEvent('x.pipeshub.provenance.recorded', { invocationId: 'i9', toolId: 'tracker@1/search', rule: 'connector', provenance: { readers: 'public', integrity: 'first_party', sources: [] } }, { critical: false });
      const complete = async (event: Parameters<typeof ending>[0][number]) => (await ending([event])).label?.complete;
      expect(await complete(said(true))).to.equal(false);
      expect(await complete(older)).to.equal(false);
      expect(await complete(said(false))).to.equal(true);
    });

    it("a sub-agent's connector call that failed leaves its parent's answer label unknown; one refused does not", async () => {
      const call = (rule: string) =>
        workerEvent('x.pipeshub.provenance.recorded', { invocationId: 'c9', toolId: 'tracker@1/search', rule, provenance: { readers: 'public', integrity: 'first_party', sources: [] } }, { critical: false });
      const whole = workerEvent('x.pipeshub.answer.finalized', { answerMarkdown: 'Found.', citations: [], label: { complete: true, sources: [] } });
      const parents = async (rule: string) => (await ending([], [call(rule), whole])).label?.complete;
      expect(await parents('connector_failed')).to.equal(false);
      expect(await parents('connector_refused')).to.equal(true);
    });

    it('an answer written from a memory alone, with no tool call, carries what the memory was learned from', async () => {
      const recalled = (complete: boolean) =>
        workerEvent(
          'x.pipeshub.memory.recalled',
          {
            entries: [{ memoryId: 'm1', scope: 'user', kind: 'fact', label: { complete, sources: complete ? [{ kind: 'indexed', recordId: PRIVATE }] : [], unnamedReads: false } }],
            chars: 10,
            truncated: false,
          },
          { critical: false },
        );
      for (const [complete, recordIds] of [[true, [PRIVATE]], [false, []]] as const) {
        const transcript = await ending([recalled(complete)]);
        if (transcript.kind !== 'answer') throw new Error('expected an answer');
        expect(transcript.completion.sourcesRead).to.deep.equal({ recordIds, complete, callsCounted: true, ...(complete && { told: recordIds }), memories: true });
      }
    });

    describe('a memory counts by its own sources, whatever else the run was given', () => {
      const memory = (...ids: string[]) =>
        workerEvent(
          'x.pipeshub.memory.recalled',
          {
            entries: [{ memoryId: 'm1', scope: 'user', kind: 'fact', label: { complete: true, sources: ids.map((recordId) => ({ kind: 'indexed', recordId })), unnamedReads: false } }],
            chars: 10,
            truncated: false,
          },
          { critical: false },
        );
      /** The normal mode searches before its model runs: what it found is journaled with no call. */
      const searchedFirst = workerEvent('x.pipeshub.citations.recorded', { records: { v1: { id: 'rec-open' } } }, { critical: false });
      const listOf = async (...events: Parameters<typeof ending>[0]) => {
        const transcript = await ending(events);
        if (transcript.kind !== 'answer') throw new Error('expected an answer');
        return transcript.completion.sourcesRead as SourcesRead | undefined;
      };

      // Agent mode searches only by a call: with its searches off, or on and none called, its journal is the same.
      it('agent mode, searches off or on and unused, nothing picked: the memory is all it was given', async () => {
        expect(await listOf(memory(PRIVATE))).to.deep.equal({ recordIds: [PRIVATE], complete: true, callsCounted: true, told: [PRIVATE], memories: true });
      });

      it('normal mode: the memory counts beside what the search before the model found', async () => {
        expect(await listOf(searchedFirst, memory(PRIVATE))).to.deep.equal({
          recordIds: [PRIVATE, 'rec-open'].sort(),
          complete: true,
          callsCounted: true,
          told: [PRIVATE],
          memories: true,
        });
        expect(await listOf(searchedFirst)).to.deep.equal({ recordIds: ['rec-open'], complete: true, callsCounted: true, memories: false });
      });

      it('a memory without sources adds none, in either', async () => {
        expect(await listOf(memory())).to.deep.equal({ recordIds: [], complete: true, callsCounted: true, memories: true });
        expect(await listOf(searchedFirst, memory())).to.deep.equal({ recordIds: ['rec-open'], complete: true, callsCounted: true, memories: true });
      });
    });

    it("a child whose call recorded nothing leaves its parent's list incomplete, unless the child's label is whole", async () => {
      const web = workerEvent('x.pipeshub.citations.recorded', { callId: 'call-search', webRecords: [] }, { critical: false });
      const call = workerEvent('tool.intent', { invocationId: 't1.0' });
      const ended = (complete: boolean) => workerEvent('x.pipeshub.answer.finalized', { label: { complete, sources: [] } });
      for (const [child, complete] of [
        [[call, ended(false)], false],
        [[call], false],
        [[call, ended(true)], true],
        // It called nothing, and was still given something its label can't name.
        [[ended(false)], false],
      ] as const) {
        const transcript = await ending([web], [...child]);
        if (transcript.kind !== 'answer') throw new Error('expected an answer');
        expect(transcript.completion.sourcesRead).to.deep.equal({ recordIds: [], complete, callsCounted: true, memories: false });
      }
    });

    it('names a read: also a file or a record a message sent meanwhile brought, not its words alone', () => {
      const queued = (data: Record<string, unknown>) => namesARead([{ type: 'input.queued', data }]);
      expect(queued({ attachments: [{ recordId: 'a' }] })).to.equal(true);
      expect(queued({ recordIds: ['a'] })).to.equal(true);
      expect(queued({ messageSeq: 2 })).to.equal(false);
    });

    describe('a run that failed', () => {
      const read: JournalEventInput = {
        type: 'x.pipeshub.citations.recorded',
        schemaVersion: 1,
        critical: false,
        visibility: 'owner',
        data: { callId: 'call-search', records: { v1: { id: PRIVATE, record_name: 'plan.md' } } },
      };
      /** A recorded run that answered, took an added message and answered again, up to that message. */
      const steered = readJournal('agent_steered_after_answer').events;
      const upTo = (type: string) =>
        steered.slice(0, steered.findIndex((event) => event.type === type) + 1).filter((event) => event.writer === 'worker' || event.type === 'input.queued').map(asInput);

      it('carries it when it keeps an answer it gave before an added message', async () => {
        const transcript = await ending([read], undefined, true, upTo('input.consumed'));
        if (transcript.kind !== 'failure') throw new Error('expected a failure');
        expect(transcript.parts?.map((part) => part['type'])).to.deep.equal(['text', 'user_input', 'text']);
        expect(transcript.sourcesRead).to.deep.equal({ recordIds: [PRIVATE], complete: true, memories: false });
      });

      it('keeps no earlier answer when what it read is not known in full', async () => {
        const unknown = { ...read, data: { callId: 'call-search', finalResults: [{ content: 'text' }] } };
        const transcript = await ending([unknown], undefined, true, upTo('input.consumed'));
        if (transcript.kind !== 'failure') throw new Error('expected a failure');
        expect(transcript.sourcesRead?.complete).to.equal(false);
        expect(transcript.parts?.map((part) => part['type'])).to.deep.equal(['user_input', 'text']);
        expect(transcript.parts?.some((part) => part['keptAnswer'] === true)).to.equal(false);
      });

      it('keeps it beside a live item, its own or one of a turn the chat took over', async () => {
        const label = { complete: true, sources: [{ kind: 'live', connector: 'JIRA', externalRecordId: 'KEY-1' }] };
        const taken: JournalEventInput = {
          type: 'x.pipeshub.history.labelled',
          schemaVersion: 1,
          critical: false,
          visibility: 'owner',
          data: { transcriptDigest: `sha256:${'a'.repeat(64)}`, label },
        };
        const written = steered.find((event) => event.type === 'x.pipeshub.answer.finalized');
        if (written === undefined) throw new Error('the journal holds no written answer');
        const steps = [...upTo('input.consumed'), { ...asInput(written), data: { ...written.data, outcome: 'error', label } }];
        for (const events of [steps, [taken, ...steps]]) {
          const transcript = await ending([read], undefined, true, events);
          if (transcript.kind !== 'answer') throw new Error('expected an answer');
          const { parts, sourcesRead } = transcript.completion;
          expect((parts as Array<Record<string, unknown>>).filter((part) => part['keptAnswer'] === true)).to.have.length(1);
          expect(sourcesRead).to.deep.include({ recordIds: [PRIVATE], complete: true });
        }
      });

      it('at its deadline too keeps an earlier answer only when what it read is known in full', async () => {
        const kept = async (event: JournalEventInput): Promise<unknown[]> => {
          const transcript = await ending([event], undefined, true, upTo('input.consumed'), 'deadline_exceeded');
          if (transcript.kind !== 'answer') throw new Error('expected the deadline answer');
          const { parts } = transcript.completion;
          if (!Array.isArray(parts)) throw new Error('expected parts on the deadline answer');
          return parts.filter((part: Record<string, unknown>) => part['keptAnswer'] === true);
        };
        expect(await kept(read)).to.have.length(1);
        expect(await kept({ ...read, data: { callId: 'call-search', finalResults: [{ content: 'text' }] } })).to.deep.equal([]);
      });

      it('carries it when it keeps no answer too', async () => {
        const transcript = await ending([read], undefined, true, upTo('model.response'));
        if (transcript.kind !== 'failure') throw new Error('expected a failure');
        expect(transcript.sourcesRead).to.deep.equal({ recordIds: [PRIVATE], complete: true, memories: false });
      });
    });

    it('a question asked before the run, which has no parts, carries it too', async () => {
      const files: JournalEventInput = {
        type: 'x.pipeshub.citations.recorded',
        schemaVersion: 1,
        critical: false,
        visibility: 'owner',
        data: { records: { v1: { id: PRIVATE, record_name: 'plan.md' } } },
      };
      const transcript = await ending([files], undefined, true, undefined, undefined, 'agent_pre_run_clarification');
      if (transcript.kind !== 'answer') throw new Error('expected an answer');
      expect(transcript.completion).to.not.have.property('parts');
      expect(transcript.completion.sourcesRead).to.deep.equal({ recordIds: [PRIVATE], complete: true, callsCounted: true, memories: false });
    });

    it('a run that read nothing it can name keeps no list, though a memory reached it: its journal tells', async () => {
      const recalled = workerEvent(
        'x.pipeshub.memory.recalled',
        { entries: [{ memoryId: 'm1', scope: 'user', kind: 'fact', label: { complete: true, sources: [], unnamedReads: false } }], chars: 10, truncated: false },
        { critical: false },
      );
      // `ending` asks the run's journal.
      const transcript = await ending([recalled], undefined, false);
      if (transcript.kind !== 'answer') throw new Error('expected an answer');
      expect(transcript.completion).to.not.have.property('sourcesRead');
    });

    it('says a memory reached a sub-agent too; stored and read back', async () => {
      const search = workerEvent('x.pipeshub.citations.recorded', { records: { v1: { id: 'rec-open' } } }, { critical: false });
      const looked = workerEvent(
        'x.pipeshub.citations.recorded',
        { callId: 'c1', skillLabels: [{ memory: 'm1', skill: 'memory/m1', label: { complete: true, sources: [] } }] },
        { critical: false },
      );
      for (const [child, said] of [[looked, true], [search, false]] as const) {
        const transcript = await ending([search], [child]);
        if (transcript.kind !== 'answer') throw new Error('expected an answer');
        expect(parseSourcesRead(transcript.completion.sourcesRead)?.memories).to.equal(said);
      }
    });

    it('a run whose call recorded nothing, and whose label is not whole, carries none', async () => {
      const transcript = await ending([], undefined, false);
      if (transcript.kind !== 'answer') throw new Error('expected an answer');
      expect(transcript.completion.sourcesRead).to.equal(undefined);
    });
  });

  describe('the answers after one that ran code, from the worker’s events to what another person is shown', () => {
    const [ASKER, READER, SOURCE] = ['d00000000000000000000001', 'c00000000000000000000002', 'rec-1'];
    type Turn = 'code' | 'plain' | 'connector';

    afterEach(() => setConversationRepository());

    /** What a worker journals of a turn: it lists what reached the answer unless some turn so far read what no list names. */
    const journaled = (turn: Turn, whole: boolean, asAgent: boolean): JournalEventInput[] => {
      const note = (type: string, data: Record<string, unknown>) => workerEvent(type, data, { critical: false });
      const sources = [{ kind: 'indexed', recordId: SOURCE }];
      return [
        ...(turn === 'code'
          ? [note('x.pipeshub.citations.recorded', { callId: 'c1', records: { v1: { id: SOURCE } }, ...(asAgent && { asAgent }) })]
          : []),
        ...(whole
          ? [note('x.pipeshub.citations.recorded', { skillLabels: [{ skill: 'harness/answer_sources', label: { complete: true, sources, unnamedReads: false } }] })]
          : []),
        note('x.pipeshub.answer.finalized', {
          outcome: 'answered', answer: '42', partTexts: ['42'], citations: [], confidence: null,
          // Its own work: a plain answer did none, so its label is whole whatever the turns before it read.
          label: { complete: turn === 'plain', sources: [], integrity: 'first_party' },
        }),
      ];
    };

    /** Which answers `opens` lets the reader see, once every turn of the chat is written. */
    const shown = async (turns: readonly Turn[], opens: readonly string[], asAgent: boolean): Promise<boolean[]> => {
      setConversationRepository({ listLabelledAnswers: answersWithoutLabels, listRedactedRecordIds: () => Promise.resolve([]) } as never);
      const clock = contractClock();
      const backend = inMemoryBackend(clock);
      const h = createContractHarness(backend, clock);
      h.setRollout({ ...HARNESS_ENABLED, harnessMajor: 2 });
      const transcripts: RunTranscript[] = [];
      const store = new Proxy(backend.executionStore, {
        get: (target, property) => {
          if (property === 'commit')
            return (...args: Parameters<ExecutionStore['commit']>) => {
              if (args[2] !== undefined) transcripts.push(args[2]);
              return target.commit(...args);
            };
          const value: unknown = Reflect.get(target, property, target);
          return typeof value === 'function' ? (value.bind(target) as unknown) : value;
        },
      }) as ExecutionStore;
      const service = new ExecutionService({
        store,
        journal: backend.journal,
        journals: new JournalService(backend.payloads, testCipher()),
        capabilities: DURABLE_CAPABILITIES,
      });
      const { orgId } = h.tenant;
      const rows: Array<ViewerMessage & Record<string, unknown>> = [];
      h.setSenderHistory(async () => ({
        given: await sourcesGivenBy(viewerOf(ASKER, orgId), rows, rows, { ownerId: ASKER, agentChat: asAgent }),
      }));
      let sessionId: string | undefined;
      for (const [n, turn] of turns.entries()) {
        clock.set(1_000 + n * 100);
        const admitted = await h.admit(sessionId === undefined ? {} : { sessionId }, `run-${n}`);
        sessionId = admitted.run.sessionId;
        const run = (await service.claim({ orgId, runId: `run-${n}`, workerId: 'worker-a', attemptId: `attempt-${n}`, leaseDurationMs: 60_000 })).run;
        await service.commit({
          commandId: `commit-${n}`, orgId, runId: run.runId, workerId: 'worker-a', attemptId: `attempt-${n}`, fence: run.fence,
          events: journaled(turn, !turns.slice(0, n + 1).includes('connector'), asAgent),
          legacyEvents: [], outbox: [], transition: { status: 'completed', outcome: 'answer' },
        });
        const transcript = transcripts.at(-1);
        if (transcript?.kind !== 'answer') throw new Error('expected an answer');
        const { completion, label } = transcript;
        // The case at hand: Node keeps the label joined with those before it, unknown on a plain answer too.
        expect(label?.complete, `label ${n}`).to.equal(false);
        rows.push(
          { _id: `q${n}`, messageType: 'user_query', content: 'q', authorUserId: ASKER },
          {
            _id: `a${n}`, messageType: 'bot_response', content: completion.answer as string, requestedBy: ASKER, citations: [],
            parts: turn === 'plain' ? [] : [{ type: 'tool_call', toolCallId: 't', toolName: turn === 'code' ? 'run_code' : 'jira__search', status: 'completed' }],
            sourcesRead: completion.sourcesRead, sourcesGiven: run.sourcesGiven, label,
          } as unknown as ViewerMessage & Record<string, unknown>,
        );
      }
      const known = newReadable();
      known.asked.add(`i:${SOURCE}`);
      for (const id of opens) known.ids.add(id);
      const seen = await redactMessagesFor(undefined as never, viewerOf(READER, orgId), rows, (m) => (m as { requestedBy?: string }).requestedBy ?? ASKER, {
        known,
        whole: true,
      });
      return seen.filter((m) => m.messageType === 'bot_response').map((m) => (m as { answerHidden?: unknown }).answerHidden === undefined);
    };

    it('three plain ones are shown to whoever can open the source, and to nobody else', async () => {
      const chat: Turn[] = ['code', 'plain', 'plain', 'plain'];
      for (const asAgent of [false, true]) {
        expect((await shown(chat, [SOURCE], asAgent)).slice(1), `agent ${asAgent}`).to.deep.equal([true, true, true]);
        expect((await shown(chat, [], asAgent)).slice(1), `agent ${asAgent}`).to.deep.equal([false, false, false]);
      }
    });

    it('those after one that read what no list names stay hidden', async () => {
      for (const asAgent of [false, true])
        expect((await shown(['code', 'plain', 'connector', 'plain', 'plain'], [SOURCE], asAgent)).slice(3), `agent ${asAgent}`).to.deep.equal([false, false]);
    });
  });
});
