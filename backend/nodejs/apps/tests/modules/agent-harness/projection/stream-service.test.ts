import { createHash } from 'node:crypto';
import fs from 'fs';
import path from 'path';
import { expect } from 'chai';
import sinon from 'sinon';
import { InMemoryJournalTail } from '../../../../src/modules/agent-harness/adapters/in-memory-journal-tail';
import { InMemoryPayloadStore } from '../../../../src/modules/agent-harness/adapters/in-memory-journal-store';
import { InMemoryLiveBus } from '../../../../src/modules/agent-harness/adapters/in-memory-live-bus';
import { HarnessLogger } from '../../../../src/modules/agent-harness/application/harness-log';
import { JournalService } from '../../../../src/modules/agent-harness/application/journal-service';
import { RunJournalReader } from '../../../../src/modules/agent-harness/application/run-journal-reader';
import { HarnessRun } from '../../../../src/modules/agent-harness/domain/execution';
import { JournalEvent } from '../../../../src/modules/agent-harness/domain/journal';
import { SessionErasedError } from '../../../../src/modules/agent-harness/domain/errors';
import { AguiFrame } from '../../../../src/modules/agent-harness/projection/frames';
import { FrameSink, RunStreamService, StreamHandle } from '../../../../src/modules/agent-harness/projection/stream-service';
import { TAKE_BACK, type OwnSources } from '../../../../src/modules/agent-harness/projection/live-sources';
import { sourcesGivenBy, viewerOf } from '../../../../src/modules/enterprise_search/utils/viewer-redaction';
import { OwnRunViews } from '../../../../src/modules/agent-harness/application/own-answers';
import { parseStreamId } from '../../../../src/modules/agent-harness/projection/stream-id';
import {
  GoldenJournal,
  JOURNALS_DIR,
  liveSteps,
  normalizeFrames,
  withoutActionMarks,
  withoutPartsLeftOut,
  parseSse,
  project,
  readJournal,
  rechunked,
} from '../../../contracts/support/durable';
import { testCipher } from '../support/data-protection';
import { InMemoryRecordReadAccess } from '../../../../src/modules/agent-harness/adapters/in-memory-record-access';
import { RunConversationView } from '../../../../src/modules/agent-harness/ports/conversation-reader';
import { redactRunConversationFor } from '../../../../src/modules/enterprise_search/utils/utils';
import { configureHeldSources } from '../../../../src/modules/enterprise_search/utils/viewer-redaction';
import { configureVisibility, resetVisibility } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { FAILED_FOR_OTHERS } from '../../../../src/modules/agent-harness/projection/audiences';
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command';
import { SharedCitationService } from '../../../../src/modules/agent-harness/application/shared-citations';
import { InMemoryArtifactReadAccess } from '../../../../src/modules/agent-harness/adapters/in-memory-artifact-access';
import { SharedArtifactService } from '../../../../src/modules/agent-harness/application/shared-artifacts';
import { finishedConversation, indexed, leaksOf, live, liveCitation, recordCitation, webCitation, withCitations } from '../support/citations';

type Line = [level: string, message: string, meta: Record<string, unknown>];

function recording(): { logger: HarnessLogger; lines: Line[] } {
  const lines: Line[] = [];
  const at = (level: string) => (message: string, meta: Record<string, unknown> = {}) => {
    lines.push([level, message, meta]);
  };
  return { lines, logger: { debug: at('debug'), info: at('info'), warn: at('warn'), error: at('error') } };
}

class Sink implements FrameSink {
  body = '';
  ended = false;
  /** Frames after which the socket reports a full buffer. */
  congestAfter = Number.POSITIVE_INFINITY;
  /** Bytes unsent while it is full. */
  unsent = 2 * 1024 * 1024;
  private drain: (() => void) | null = null;
  private writes = 0;

  write(chunk: string): boolean {
    this.body += chunk;
    if (chunk.startsWith(':')) return true;
    this.writes += 1;
    return this.writes < this.congestAfter;
  }
  end(): void {
    this.ended = true;
  }
  onDrain(listener: () => void): void {
    this.drain = listener;
  }
  drained(): void {
    this.congestAfter = Number.POSITIVE_INFINITY;
    this.drain?.();
  }
  get pending(): number {
    return this.writes >= this.congestAfter ? this.unsent : 0;
  }
  frames(): AguiFrame[] {
    // Without the comments that keep the connection open.
    return parseSse(this.body.replace(/^:.*\n\n/gm, '')).map((f) => f.frame);
  }
}

/** What a check says of `asked` when `can` are the ones that can be opened. */
const saidOf = (asked: readonly string[], can: readonly string[]): OwnSources => ({
  open: new Set(asked.filter((id) => can.includes(id))),
  denied: new Set(asked.filter((id) => !can.includes(id))),
});

/** A run whose journal grows as the test commits, with a LiveBus the "worker" publishes to. */
class World {
  readonly journal: GoldenJournal;
  readonly visible: JournalEvent[] = [];
  readonly tail = new InMemoryJournalTail();
  readonly bus = new InMemoryLiveBus();
  readonly log = recording();
  readonly service: RunStreamService;
  readonly run: HarnessRun;
  readonly records = new InMemoryRecordReadAccess();
  readonly artifacts = new InMemoryArtifactReadAccess();
  conversationReads = 0;
  /** The finished conversation as stored, when a test says what it holds. */
  stored: Record<string, unknown> | undefined;
  /** What the watcher may read of the finished conversation: all of it, unless a test says otherwise. */
  view: RunConversationView = (_viewer, conversation) => Promise.resolve(conversation);
  /** Journal events a Node's service was handed that it had not been handed before, summed over the Nodes. */
  eventsRead = 0;
  /** Events handed again to a Node that had them: at most its last one, a read (the reader's erasure check). */
  eventsReread = 0;
  storeReads = 0;
  /** Whether the chat hides the run's answer from its actor now; asked once per stream of an ended run. */
  readonly hidden = sinon.stub().resolves(false);
  /** Which sources of a running answer its actor can open now: all of them, unless a test says otherwise. */
  readonly openNow = sinon
    .stub<[{ orgId: string; userId: string; recordIds: readonly string[] }], Promise<OwnSources>>()
    .callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, recordIds)));
  /** Runs whose journal can't be read now. */
  readonly unreadable = new Set<string>();
  /** The rule itself in place of `hidden`, where a test has the request a job belongs to. */
  ownRuns: OwnRunViews | undefined;
  /** The session was erased: every event of the run is a tombstone. */
  erased = false;
  /** A stream service over the same journal, tail and bus that has read nothing yet: another Node. */
  readonly anotherNode: (shared?: (reader: RunJournalReader) => void) => RunStreamService;

  constructor(
    scenario: string,
    pieces = 3,
    liveBus = true,
    cited: unknown[] | null = null,
    conversationCited: unknown[] | null = cited,
  ) {
    const recorded = readJournal(scenario);
    this.journal = cited === null ? rechunked(recorded, pieces) : withCitations(rechunked(recorded, pieces), cited);
    this.run = {
      runId: recorded.runId,
      orgId: 'org-1',
      sessionId: recorded.sessionId,
      actorId: 'user-1',
      input: { query: recorded.query } as HarnessRun['input'],
      createdAt: 1_000,
      updatedAt: 2_000,
    } as HarnessRun;
    const readerOf = (seen: Set<JournalEvent>) => ({
      readRun: (_org: string, runId: string, after: number, limit: number) => {
        const page = this.visible.filter((e) => e.runId === runId && e.seq > after).slice(0, limit);
        this.storeReads += 1;
        if (this.unreadable.has(runId)) return Promise.reject(new Error('down'));
        // As the sealed journal answers a tombstone (E7).
        if (this.erased && page.length > 0) return Promise.reject(new SessionErasedError());
        for (const event of page) {
          if (seen.has(event)) this.eventsReread += 1;
          else this.eventsRead += 1;
          seen.add(event);
        }
        return Promise.resolve(page);
      },
    });
    this.anotherNode = (shared) => {
      const journal = readerOf(new Set());
      const journals = new JournalService(new InMemoryPayloadStore(), testCipher());
      // The Node's one reader of run journals, as its commits and its streams share it.
      const runJournal = new RunJournalReader({ journal, journals, logger: this.log.logger });
      shared?.(runJournal);
      return new RunStreamService({
        journal,
        journals,
        runJournal,
        tail: this.tail,
        conversations: {
          finishedConversation: () => {
            this.conversationReads += 1;
            return Promise.resolve(
              this.stored ?? {
                title: recorded.query,
                ...finishedConversation(recorded.sessionId, conversationCited ?? [], recorded.runId),
                initiator: 'user-1',
              },
            );
          },
        },
        conversationView: (viewer, conversation, opts) => this.view(viewer, conversation, opts),
        liveBus: liveBus ? this.bus : null,
        logger: this.log.logger,
        sharedCitations: new SharedCitationService(this.records, this.log.logger),
        sharedArtifacts: new SharedArtifactService(this.artifacts, this.log.logger),
        ownRuns: this.ownRuns ?? { hidden: this.hidden },
        ownSources: (asked) => this.openNow(asked),
        ownBrought: () => Promise.resolve(new Set()),
      });
    };
    this.service = this.anotherNode();
  }

  /** Makes the journal through `seq` committed; the seq of the run's last committed event. */
  store(seq: number): number {
    for (const event of this.journal.events) {
      if (event.seq <= seq && !this.visible.includes(event)) this.visible.push(event);
    }
    return Math.max(0, ...this.visible.filter((e) => e.runId === this.journal.runId).map((e) => e.seq));
  }

  /** Commits the journal through `seq` and signals the tail. */
  commit(seq: number): void {
    this.store(seq);
    this.tail.changed('org-1', this.journal.runId);
  }

  /** The worker's run: each delta after the journal head it followed, then the rest. */
  async runWorker(): Promise<void> {
    for (const recorded of this.journal.live) {
      this.commit(recorded.afterSeq);
      await settle();
      this.bus.publish(recorded.frame);
      await settle();
    }
    this.commit(Number.MAX_SAFE_INTEGER);
    await settle();
  }

  logged(event: string): Line[] {
    return this.log.lines.filter(([, message]) => message === event);
  }
}

const settle = async (): Promise<void> => {
  for (let i = 0; i < 10; i += 1) await new Promise((resolve) => setImmediate(resolve));
};

/** The legacy golden's frames; a durable stream is held to them with its snapshots as the legacy relay sends them. */
const legacyFrames = (scenario: string): AguiFrame[] => {
  return parseSse(fs.readFileSync(path.join(__dirname, '..', '..', '..', 'contracts', 'golden', `${scenario}.sse`), 'utf8')).map((f) => f.frame);
};

/** The parts the scenario's run stored (`durable-frames.test.ts` and the Python fold are held to the same file). */
const storedParts = (scenario: string): unknown[] => {
  const file = path.join(JOURNALS_DIR, `${scenario}.parts.json`);
  return (JSON.parse(fs.readFileSync(file, 'utf8')) as { parts: unknown[] }).parts;
};

/**
 * A durable stream's frames as the legacy relay sends them: it may leave the steps out of the closing state
 * (`checked-relay.ts`), so the durable one's are checked here, before they are taken off.
 */
const asLegacySends = (frames: AguiFrame[], scenario: string): AguiFrame[] => {
  const closing = frames.find((f) => (f['snapshot'] as { final?: boolean } | undefined)?.final === true);
  expect((closing?.['snapshot'] as { parts?: unknown[] } | undefined)?.parts, 'the closing state has the steps the run stored').to.deep.equal(storedParts(scenario));
  return normalizeFrames(withoutPartsLeftOut(withoutActionMarks(frames), legacyFrames(scenario)));
};

const text = (frames: AguiFrame[], type = 'TEXT_MESSAGE_CONTENT'): string =>
  frames.filter((f) => f.type === type).map((f) => String(f['delta'])).join('');

describe('agent-harness projection: RunStreamService', () => {
  it('streams a run live to its end with the legacy frames, then ends the response', async () => {
    const world = new World('agent_quick_tool_call');
    const sink = new Sink();
    const handle = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query }, sink);
    await world.runWorker();
    await handle.done;
    expect(sink.ended).to.equal(true);
    expect(asLegacySends(sink.frames(), 'agent_quick_tool_call')).to.deep.equal(normalizeFrames(legacyFrames('agent_quick_tool_call')));
    expect(parseSse(sink.body).filter((f) => f.id?.startsWith('d:')).length, 'tokens streamed live').to.be.greaterThan(1);
    expect(world.logged('projection.subscribe')[0]?.[2]).to.include({ runId: world.run.runId, resume: 'fresh', livebus: 'redis' });
    expect(world.logged('projection.unsubscribe')[0]?.[2]).to.include({ reason: 'terminal' });
    expect(world.tail.watching).to.equal(0);
  });

  it('an answer hidden as its run ends is in no frame after that: the last one says how the run ended, as a reconnect does', async () => {
    const TEXT = 'You get 25 days of paid leave a year.';
    for (const isHidden of [true, false]) {
      const world = new World('agent_quick_tool_call');
      const sink = new Sink();
      const handle = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query }, sink);
      const answered = world.journal.events.find((e) => e.type === 'x.pipeshub.answer.finalized')!;
      world.commit(answered.seq);
      await settle();
      expect(text(sink.frames()), 'shown while it ran').to.include('25 days');
      world.hidden.resolves(isHidden);
      world.commit(Number.MAX_SAFE_INTEGER);
      await handle.done;
      const last = sink.frames().filter((f) => f.type === 'STATE_SNAPSHOT').at(-1)!['snapshot'] as Record<string, unknown>;
      expect(last).to.deep.include({ final: true, answer: isHidden ? '' : TEXT });
      expect(JSON.stringify(last).includes('25 days')).to.equal(!isHidden);
      // Hidden, it keeps the one part that ends it, with no word in it, as a fresh stream of it does; and no step.
      const parts = (last['parts'] ?? []) as Array<Record<string, unknown>>;
      if (isHidden) expect(parts.map((p) => [p['type'], p['content']])).to.deep.equal([['text', '']]);
      else expect(parts.map((p) => p['type'])).to.include('tool_call');
    }
  });

  it("a sub-agent's run whose answer is hidden as it ends: its last state names no goal; a person's own question stays", async () => {
    const goalAtEnd = async (over: Partial<HarnessRun>, isHidden: boolean) => {
      const world = new World('agent_quick_tool_call');
      const query = String(world.run.input?.query);
      const sink = new Sink();
      const handle = world.service.open({ run: { ...world.run, ...over }, audience: 'owner' }, sink);
      world.commit(world.journal.events.find((e) => e.type === 'x.pipeshub.answer.finalized')!.seq);
      await settle();
      world.hidden.resolves(isHidden);
      world.commit(Number.MAX_SAFE_INTEGER);
      await handle.done;
      const states = sink
        .frames()
        .filter((f) => f.type === 'STATE_SNAPSHOT')
        .map((f) => f['snapshot'] as Record<string, unknown>)
        .filter((state) => state['run_id'] === world.run.runId && 'goal_description' in state);
      return { goal: states.at(-1)!['goal_description'], query };
    };
    const child = { parent: { runId: 'run-root' } } as Partial<HarnessRun>;
    expect((await goalAtEnd(child, true)).goal).to.equal('');
    expect((await goalAtEnd(child, false)).goal).to.not.equal('');
    const own = await goalAtEnd({}, true);
    expect(own.goal).to.equal(own.query);
  });

  it('T2: a new message\'s first delta waits for the journal, so a consumed steering input is shown before it', async () => {
    const world = new World('agent_steered_during_tool', 3);
    const sink = new Sink();
    const handle = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query }, sink);
    const second = world.journal.live.findIndex((d) => d.frame.modelAttempt === 2);
    for (const recorded of world.journal.live.slice(0, second)) {
      world.commit(recorded.afterSeq);
      await settle();
      world.bus.publish(recorded.frame);
      await settle();
    }
    // The consumption is committed, but the tail has not woken the stream when the next message streams.
    const consumed = world.journal.events.find((e) => e.type === 'input.consumed')!.seq;
    for (const event of world.journal.events) {
      if (event.seq <= consumed && !world.visible.includes(event)) world.visible.push(event);
    }
    for (const recorded of world.journal.live.slice(second)) world.bus.publish(recorded.frame);
    await settle();
    const frames = sink.frames();
    const input = frames.findIndex((f) => f.type === 'CUSTOM' && f['name'] === 'user_input');
    const starts = frames.map((f, i) => (f.type === 'TEXT_MESSAGE_START' ? i : -1)).filter((i) => i >= 0);
    expect(input).to.be.greaterThan(-1);
    expect(starts[starts.length - 1]).to.be.greaterThan(input);
    world.commit(Number.MAX_SAFE_INTEGER);
    await handle.done;
    expect(normalizeFrames(sink.frames())).to.deep.equal(
      normalizeFrames(project(world.journal, liveSteps(world.journal)).map((f) => f.frame)),
    );
  });

  it('L-1: a reconnect mid-message with Last-Event-ID continues with no gap and no duplicate', async () => {
    const world = new World('agent_quick_tool_call', 4);
    const first = new Sink();
    const tab = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query }, first);
    // The tab closes two deltas into the answer's message (turn 1 only announced its tool's arguments).
    const live = world.journal.live;
    const cut = live.findIndex((d) => d.frame.kind === 'text_delta') + 2;
    world.commit(live[cut - 1]!.afterSeq);
    await settle();
    for (const d of live.slice(0, cut)) world.bus.publish(d.frame);
    await settle();
    tab.close();
    const received = parseSse(first.body);
    const lastId = received[received.length - 1]!.id!;
    expect(lastId.startsWith('d:')).to.equal(true);

    for (const d of live.slice(cut)) world.bus.publish(d.frame);
    const second = new Sink();
    const resumed = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query, lastEventId: lastId }, second);
    await settle();
    world.commit(Number.MAX_SAFE_INTEGER);
    await resumed.done;
    const all = [...received.map((f) => f.frame), ...second.frames()];
    expect(text(all)).to.equal('You get 25 days of paid leave a year.');
    expect(asLegacySends(all, 'agent_quick_tool_call')).to.deep.equal(normalizeFrames(legacyFrames('agent_quick_tool_call')));
    expect(world.logged('projection.subscribe')[1]?.[2]).to.include({ resume: 'delta' });
  });

  describe('QA22-9: a reconnect reads the journal after its cursor, not the run (PERF-B, QA22-F3)', () => {
    /** A tab that followed the first half of the run live and then dropped; `cursor` is its last frame's id. */
    const droppedTab = async () => {
      const world = new World('agent_quick_tool_call', 4);
      const first = new Sink();
      const request = { run: world.run, audience: 'owner' as const, title: world.journal.query };
      const tab = world.service.open(request, first);
      const live = world.journal.live;
      const cut = Math.floor(live.length / 2);
      for (const d of live.slice(0, cut)) {
        world.commit(d.afterSeq);
        await settle();
        world.bus.publish(d.frame);
        await settle();
      }
      tab.close();
      const received = parseSse(first.body);
      const cursor = received.at(-1)!.id!;
      const finish = async (): Promise<void> => {
        for (const d of live.slice(cut)) {
          world.commit(d.afterSeq);
          await settle();
          world.bus.publish(d.frame);
          await settle();
        }
        world.commit(Number.MAX_SAFE_INTEGER);
      };
      const runEvents = world.journal.events.filter((e) => e.runId === world.run.runId);
      const afterCursor = runEvents.filter((e) => e.seq > parseStreamId(cursor)!.position.seq).length;
      return { world, request: { ...request, lastEventId: cursor }, received, finish, runEvents: runEvents.length, afterCursor };
    };

    it('PERFB-16: on the Node that served the run, a reconnect reads at most the events after its cursor; a finished run costs it none', async () => {
      const { world, request, received, finish, runEvents, afterCursor } = await droppedTab();
      expect(afterCursor).to.be.greaterThan(0).and.lessThan(runEvents);
      const readBefore = world.eventsRead;

      world.eventsRead = 0;
      const second = new Sink();
      const resumed = world.service.open(request, second);
      await finish();
      await resumed.done;

      expect(world.eventsRead, 'events read by the resumed stream').to.be.at.most(afterCursor);
      expect(world.eventsRead, 'every event read once').to.equal(runEvents - readBefore);
      expect(world.eventsReread, 'and the last one held again, a read').to.be.at.most(world.storeReads);
      const all = [...received.map((f) => f.frame), ...second.frames()];
      expect(asLegacySends(all, 'agent_quick_tool_call')).to.deep.equal(normalizeFrames(legacyFrames('agent_quick_tool_call')));

      world.eventsRead = 0;
      const again = new Sink();
      await world.service.open(request, again).done;
      expect(world.eventsRead, 'events read resuming a finished run').to.equal(0);
      expect(normalizeFrames(again.frames())).to.deep.equal(normalizeFrames(second.frames()));
    });

    it('PERFB-17: a Node that never read the run reads it once, and answers a reconnect with the same frames', async () => {
      const { world, request, finish, runEvents } = await droppedTab();
      await finish();
      const warm = new Sink();
      await world.service.open(request, warm).done;

      world.eventsRead = 0;
      const elsewhere = world.anotherNode();
      const cold = new Sink();
      await elsewhere.open(request, cold).done;

      expect(world.eventsRead, 'the run, once').to.equal(runEvents);
      expect(normalizeFrames(cold.frames())).to.deep.equal(normalizeFrames(warm.frames()));

      world.eventsRead = 0;
      await elsewhere.open(request, new Sink()).done;
      expect(world.eventsRead, 'a second reconnect there').to.equal(0);
    });

    it('PERFB-15: a run erased after this Node read it is not replayed from what the Node held', async () => {
      const { world, request, finish } = await droppedTab();
      await finish();
      const before = new Sink();
      await world.service.open(request, before).done;
      expect(text(before.frames())).to.not.equal('');

      world.erased = true;
      const after = new Sink();
      await world.service.open(request, after).done;
      const fresh = new Sink();
      await world.service.open({ ...request, lastEventId: undefined }, fresh).done;

      expect(after.frames(), 'resuming').to.deep.equal([]);
      expect(fresh.frames(), 'from the start').to.deep.equal([]);
      expect(after.ended && fresh.ended).to.equal(true);
      expect(world.logged('projection.failed').map(([, , meta]) => meta['errorType'])).to.deep.equal([
        'SessionErasedError',
        'SessionErasedError',
      ]);
    });

    it('PERFB-18: several subscribers of one run read each journal event from the store once between them', async () => {
      const world = new World('agent_quick_tool_call', 4);
      const request = { run: world.run, audience: 'owner' as const, title: world.journal.query };
      const sinks = [new Sink(), new Sink(), new Sink()];
      const tabs = sinks.map((sink) => world.service.open(request, sink));
      await world.runWorker();
      await Promise.all(tabs.map((tab) => tab.done));

      expect(world.eventsRead).to.equal(world.journal.events.filter((e) => e.runId === world.run.runId).length);
      for (const sink of sinks) {
        expect(asLegacySends(sink.frames(), 'agent_quick_tool_call')).to.deep.equal(normalizeFrames(legacyFrames('agent_quick_tool_call')));
      }
    });
  });

  describe('PERF-D: a stream reads nothing for a commit this Node has read (PERFC-F1)', () => {
    /** A stream on a Node whose reader the test also reads through, as that Node's commits do. */
    const following = async (): Promise<{ world: World; reader: RunJournalReader; sink: Sink; handle: { done: Promise<void>; close(): void } }> => {
      const world = new World('agent_quick_tool_call', 3, false);
      let reader!: RunJournalReader;
      const service = world.anotherNode((shared) => {
        reader = shared;
      });
      const sink = new Sink();
      const handle = service.open({ run: world.run, audience: 'owner', title: world.journal.query }, sink);
      await settle();
      return { world, reader, sink, handle };
    };
    const half = (world: World): number => world.journal.events[Math.floor(world.journal.events.length / 2)]!.seq;

    it('PERFD-12: what the run\'s commit read reaches the stream as that read answers, and the tail\'s signal for it reads nothing', async () => {
      const { world, reader, sink, handle } = await following();
      const committed = world.store(half(world));
      const before = world.storeReads;

      // The commit's own read (its receipt), then the tail's signal for each event it appended.
      await reader.read('org-1', world.run.runId, 0, committed);
      await settle();
      const projected = sink.frames().length;
      expect(projected, 'the stream projected what the commit read').to.be.greaterThan(1);
      for (let seq = 1; seq <= committed; seq += 1) world.tail.changed('org-1', world.run.runId, seq);
      await settle();

      expect(world.storeReads - before, 'one store read: the commit\'s').to.equal(1);
      expect(sink.frames().length).to.equal(projected);

      const end = world.store(Number.MAX_SAFE_INTEGER);
      await reader.read('org-1', world.run.runId, 0, end);
      await handle.done;
      expect(asLegacySends(sink.frames(), 'agent_quick_tool_call')).to.deep.equal(normalizeFrames(legacyFrames('agent_quick_tool_call')));
      expect(world.eventsRead, 'each event handed to the Node once').to.equal(
        world.journal.events.filter((e) => e.runId === world.run.runId).length,
      );
      expect(reader.following, 'the stream ended').to.equal(0);
    });

    it('PERFD-12: a signal that names a seq the stream does not have, or names none, reads the journal', async () => {
      const { world, sink, handle } = await following();
      const committed = world.store(half(world));
      let before = world.storeReads;
      world.tail.changed('org-1', world.run.runId, committed);
      await settle();
      expect(world.storeReads - before, 'another Node committed: the signal is all this stream has').to.equal(1);
      const projected = sink.frames().length;
      expect(projected).to.be.greaterThan(1);

      before = world.storeReads;
      world.tail.changed('org-1', world.run.runId);
      await settle();
      expect(world.storeReads - before, 'a safety poll says only that the journal may have grown').to.equal(1);
      expect(sink.frames().length).to.equal(projected);

      world.commit(Number.MAX_SAFE_INTEGER);
      await handle.done;
      expect(asLegacySends(sink.frames(), 'agent_quick_tool_call')).to.deep.equal(normalizeFrames(legacyFrames('agent_quick_tool_call')));
    });

    it('PERFD-12: a closed stream is handed nothing more and leaves no follower behind', async () => {
      const { world, reader, sink, handle } = await following();
      expect(reader.following).to.equal(1);
      handle.close();
      expect(reader.following).to.equal(0);
      const frames = sink.frames().length;
      await reader.read('org-1', world.run.runId, 0, world.store(half(world)));
      await settle();
      expect(sink.frames().length).to.equal(frames);
    });

    it('PERFD-12: a stream of an erased run is handed nothing: the read that would bring it is refused', async () => {
      const { world, reader, sink } = await following();
      const committed = world.store(half(world));
      await reader.read('org-1', world.run.runId, 0, committed);
      await settle();
      const frames = sink.frames().length;

      world.erased = true;
      world.store(Number.MAX_SAFE_INTEGER);
      const refused = await reader.read('org-1', world.run.runId).then(
        () => null,
        (error: unknown) => error,
      );
      await settle();
      expect(refused).to.be.instanceOf(SessionErasedError);
      expect(sink.frames().length).to.equal(frames);
    });
  });

  it('L-2: when the buffer expired, the reconnect ends the message and restarts it from the journal (logged)', async () => {
    const world = new World('agent_quick_tool_call', 4);
    const first = new Sink();
    const tab = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query }, first);
    world.commit(world.journal.live[0]!.afterSeq);
    await settle();
    world.bus.publish(world.journal.live[0]!.frame);
    await settle();
    tab.close();
    const lastId = parseSse(first.body).at(-1)!.id!;
    world.bus.expire(world.run.runId);
    const second = new Sink();
    const resumed = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query, lastEventId: lastId }, second);
    await settle();
    world.commit(Number.MAX_SAFE_INTEGER);
    await resumed.done;
    const frames = second.frames();
    expect(frames[0]).to.deep.include({ type: 'TEXT_MESSAGE_END' });
    expect(text(frames)).to.equal('You get 25 days of paid leave a year.');
    const [, , meta] = world.logged('projection.buffer_expired')[0]!;
    expect(meta).to.include({ runId: world.run.runId, choice: 'restart_message_from_journal' });
  });

  it('L-3: frames from an older fence are dropped, logged once per fence', async () => {
    const world = new World('agent_quick_tool_call');
    const sink = new Sink();
    const handle = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query }, sink);
    world.commit(world.journal.live[0]!.afterSeq);
    await settle();
    for (let n = 1; n <= 3; n += 1) {
      world.bus.publish({ ...world.journal.live[0]!.frame, fence: 0, n, data: { text: 'zombie' } });
    }
    await settle();
    await world.runWorker();
    await handle.done;
    expect(sink.body).to.not.include('zombie');
    const lines = world.logged('projection.fence_dropped');
    expect(lines).to.have.length(1);
    expect(lines[0]![2]).to.include({ staleFence: 0, currentFence: 1, runId: world.run.runId });
  });

  it('a delta lost on the bus is logged as a gap; the stream still ends with the journal\'s answer', async () => {
    const world = new World('agent_quick_tool_call');
    const sink = new Sink();
    const handle = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query }, sink);
    const first = world.journal.live[0]!;
    world.commit(first.afterSeq);
    await settle();
    world.bus.publish({ ...first.frame, n: first.frame.n + 1, data: { text: 'skipped-ahead' } });
    await settle();
    world.commit(Number.MAX_SAFE_INTEGER);
    await handle.done;
    expect(sink.body).to.not.include('skipped-ahead');
    const lines = world.logged('projection.delta_gap');
    expect(lines).to.have.length(1);
    expect(lines[0]![2]).to.include({
      runId: world.run.runId,
      fence: first.frame.fence,
      modelAttempt: first.frame.modelAttempt,
      expected: first.frame.n,
      got: first.frame.n + 1,
    });
    expect(text(sink.frames())).to.equal('You get 25 days of paid leave a year.');
  });

  it('L-4: a client that cannot keep up is resynced from the journal and the worker is never blocked', async () => {
    const world = new World('agent_quick_tool_call', 6);
    const sink = new Sink();
    const handle = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query }, sink);
    world.commit(world.journal.live[0]!.afterSeq);
    await settle();
    sink.congestAfter = sink.frames().length + 3;
    for (const d of world.journal.live) world.bus.publish(d.frame);
    await settle();
    sink.drained();
    world.commit(Number.MAX_SAFE_INTEGER);
    await handle.done;
    const frames = sink.frames();
    const starts = frames.filter((f) => f.type === 'TEXT_MESSAGE_START' && f['messageId']);
    const answerId = starts[starts.length - 1]!['messageId'];
    const answer = frames.filter((f) => f.type === 'TEXT_MESSAGE_CONTENT' && f['messageId'] === answerId).map((f) => f['delta']).join('');
    expect(answer).to.equal('You get 25 days of paid leave a year.');
    const [level, , meta] = world.logged('projection.overflow_resync')[0]!;
    expect(level).to.equal('warn');
    expect(meta).to.include({ runId: world.run.runId, choice: 'restart_message_from_journal' });
    expect(frames.at(-1)!.type).to.equal('RUN_FINISHED');
  });

  it('L-4: a burst that only fills the socket buffer, as a reload in mid-answer sends, does not end the message', async () => {
    const world = new World('agent_quick_tool_call', 6);
    const sink = new Sink();
    const handle = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query }, sink);
    world.commit(world.journal.live[0]!.afterSeq);
    await settle();
    sink.unsent = 65_536;
    sink.congestAfter = sink.frames().length;
    for (const d of world.journal.live) world.bus.publish(d.frame);
    await settle();
    // The words reach the client while the model still writes.
    const text = sink.frames().filter((f) => f.type === 'TEXT_MESSAGE_CONTENT').map((f) => f['delta']).join('');
    expect(text).to.equal('You get 25 days of paid leave a year.');
    expect(world.logged('projection.overflow_resync')).to.deep.equal([]);
    world.commit(Number.MAX_SAFE_INTEGER);
    await handle.done;
    expect(sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
  });

  it('L-5: with Redis down the stream falls back to the journal, message by message, and completes (logged)', async () => {
    const world = new World('agent_quick_tool_call');
    world.bus.failing = new Error('ECONNREFUSED');
    const sink = new Sink();
    const handle = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query }, sink);
    await world.runWorker();
    await handle.done;
    expect(parseSse(sink.body).every((f) => !f.id?.startsWith('d:'))).to.equal(true);
    expect(asLegacySends(sink.frames(), 'agent_quick_tool_call')).to.deep.equal(normalizeFrames(legacyFrames('agent_quick_tool_call')));
    const [level, , meta] = world.logged('projection.livebus_unavailable')[0]!;
    expect(level).to.equal('warn');
    expect(meta).to.include({ runId: world.run.runId, choice: 'journal_only' });
  });

  it('L-9: two tabs on the same run get the same frames; closing one changes nothing for the other', async () => {
    const world = new World('agent_react_tool_error_then_success');
    const a = new Sink();
    const b = new Sink();
    const tabA = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query }, a);
    const tabB = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query }, b);
    world.commit(world.journal.live[0]!.afterSeq);
    await settle();
    tabA.close();
    await world.runWorker();
    await tabB.done;
    const before = parseSse(a.body);
    expect(parseSse(b.body).slice(0, before.length)).to.deep.equal(before);
    expect(b.frames().at(-1)!.type).to.equal('RUN_FINISHED');
    expect(world.logged('projection.unsubscribe').map(([, , meta]) => meta['reason'])).to.deep.equal(['client_closed', 'terminal']);
  });

  it('L-14: subscribing after the run finished replays it whole from the journal', async () => {
    const world = new World('agent_cancel_mid_stream');
    world.commit(Number.MAX_SAFE_INTEGER);
    const sink = new Sink();
    const handle = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query }, sink);
    await handle.done;
    expect(asLegacySends(sink.frames(), 'agent_cancel_mid_stream')).to.deep.equal(normalizeFrames(legacyFrames('agent_cancel_mid_stream')));
  });

  it('SF-7: a surface that disconnects mid-run stops nothing; its reconnect from the last id gets exactly the rest', async () => {
    const whole = new World('agent_quick_tool_call', 4);
    const full = new Sink();
    const all = whole.service.open({ run: whole.run, audience: 'external', title: whole.journal.query }, full);
    await settle();
    whole.commit(Number.MAX_SAFE_INTEGER);
    await all.done;

    const world = new World('agent_quick_tool_call', 4);
    const first = new Sink();
    const surface = world.service.open({ run: world.run, audience: 'external', title: world.journal.query }, first);
    const outcome = world.journal.events.find((e) => e.type === 'tool.outcome')!.seq;
    world.commit(outcome);
    await settle();
    surface.close('client_closed');
    await surface.done;
    // The run goes on without a subscriber: the worker commits the rest.
    world.commit(Number.MAX_SAFE_INTEGER);
    const lastId = parseSse(first.body).at(-1)!.id!;
    const second = new Sink();
    const again = world.service.open({ run: world.run, audience: 'external', title: world.journal.query, lastEventId: lastId }, second);
    await again.done;
    // RUN_FINISHED carries the wall clock of the subscription that sent it.
    const unclocked = (body: string) =>
      parseSse(body).map((f) => JSON.parse(JSON.stringify(f).replace(/"timestamp":"[^"]+"/, '"timestamp":"<clock>"')) as unknown);
    expect([...unclocked(first.body), ...unclocked(second.body)]).to.deep.equal(unclocked(full.body));
    expect(parseSse(second.body).filter((f) => f.frame.type === 'RUN_FINISHED')).to.have.length(1);
    expect(world.logged('projection.unsubscribe').map(([, , meta]) => [meta['reason'], meta['audience']])).to.deep.equal([
      ['client_closed', 'external'],
      ['terminal', 'external'],
    ]);
    expect(world.conversationReads, 'no citation check for the owner').to.equal(1);
  });

  it('L-7: a shared viewer\'s stream carries no tool arguments, results or narration', async () => {
    const world = new World('agent_artifact_marker_answer');
    const sink = new Sink();
    const handle = world.service.open({ run: world.run, audience: 'shared', viewerId: 'user-2' }, sink);
    await world.runWorker();
    await handle.done;
    expect(sink.body).to.not.include('TOOL_CALL');
    expect(sink.body).to.not.include('TEXT_MESSAGE');
    expect(sink.body).to.not.include('art-q3\\"');
    expect(sink.body).to.include('/artifacts/-');
    // SS0: without the viewer's credential no artifact can be checked, so it is a placeholder.
    expect(sink.body).to.not.include('record:art-q3');
    expect(sink.body).to.include('::artifact_unavailable');
  });
  describe('a finished run replayed to its actor shows no more than their chat does', () => {
    const ANSWER = 'You get 25 days of paid leave a year.';
    const open = (world: World, sink: Sink, status: string, lastEventId?: string) =>
      world.service.open(
        {
          run: { ...world.run, status } as HarnessRun,
          audience: 'owner',
          title: world.journal.query,
          authorization: 'Bearer owner',
          ...(lastEventId !== undefined ? { lastEventId } : {}),
        },
        sink,
      );

    it('the chat hides its answer: the stream only says that it ran and ended', async () => {
      const world = new World('agent_quick_tool_call');
      for (const recorded of world.journal.live) world.bus.publish(recorded.frame);
      world.commit(Number.MAX_SAFE_INTEGER);
      world.hidden.resolves(true);
      const sink = new Sink();

      await open(world, sink, 'completed').done;

      const types = sink.frames().map((f) => f.type);
      // The chat's own frame comes first, as on every stream: it names the chat and the run.
      expect(types.slice(0, 2)).to.deep.equal(['CUSTOM', 'RUN_STARTED']);
      expect(types.at(-1)).to.equal('RUN_FINISHED');
      expect(types.filter((type) => /^(TEXT_MESSAGE_CONTENT|TOOL_CALL|REASONING)/.test(type))).to.deep.equal([]);
      expect(sink.body).to.not.include(ANSWER);
      expect(sink.body).to.not.include('25 days');
      expect(world.hidden.calledOnce).to.equal(true);
    });

    it('nor does a tab that reconnects after its answer was hidden', async () => {
      const world = new World('agent_quick_tool_call', 4);
      const first = new Sink();
      const tab = open(world, first, 'running');
      const cut = world.journal.live.findIndex((d) => d.frame.kind === 'text_delta') + 1;
      world.commit(world.journal.live[cut - 1]!.afterSeq);
      await settle();
      for (const d of world.journal.live.slice(0, cut)) world.bus.publish(d.frame);
      await settle();
      tab.close();
      const lastId = parseSse(first.body).at(-1)!.id!;
      for (const d of world.journal.live.slice(cut)) world.bus.publish(d.frame);
      world.commit(Number.MAX_SAFE_INTEGER);
      world.hidden.resolves(true);
      const second = new Sink();

      await open(world, second, 'completed', lastId).done;

      expect(text(second.frames())).to.equal('');
      expect(second.body).to.not.include('paid leave a year');
    });

    it('the chat shows its answer: the replay is unchanged', async () => {
      const world = new World('agent_quick_tool_call');
      world.commit(Number.MAX_SAFE_INTEGER);
      const sink = new Sink();
      await open(world, sink, 'completed').done;
      expect(sink.body).to.include('25 days');
      expect(world.hidden.calledOnce).to.equal(true);
    });

    it('a run still going streams its answer; it is asked about once, when it has ended', async () => {
      const world = new World('agent_quick_tool_call');
      world.hidden.resolves(false);
      const sink = new Sink();
      const handle = open(world, sink, 'running');
      await world.runWorker();
      await handle.done;
      expect(text(sink.frames())).to.equal(ANSWER);
      expect(world.hidden.calledOnce).to.equal(true);
      expect((world.hidden.firstCall.args[0] as HarnessRun).status).to.equal('completed');
    });

    it('a source lost while it ran: from its end on nothing of the answer is sent, nor replayed from what the bus kept', async () => {
      const world = new World('agent_quick_tool_call');
      world.hidden.resolves(true);
      const sink = new Sink();
      const handle = open(world, sink, 'running');
      await settle();
      world.commit(Number.MAX_SAFE_INTEGER);
      await handle.done;
      for (const d of world.journal.live) world.bus.publish(d.frame);
      await settle();
      expect(sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
      expect(sink.body).to.not.include('25 days');
      expect(world.hidden.calledOnce).to.equal(true);
    });
  });

  describe('what the asker of a running answer can open of its sources, asked before a frame names them', () => {
    const cited = [recordCitation('rec-open', 1), recordCitation('rec-lost', 2), webCitation(3)];
    const only = (...ids: string[]) => ({ recordIds }: { recordIds: readonly string[] }) =>
      Promise.resolve(saidOf(recordIds, ids));
    const open = (world: World, sink: Sink) => world.service.open({ run: world.run, audience: 'owner', title: world.journal.query }, sink);
    /** The worker's run with `cited` on the first delta of its answer. */
    const runCiting = async (world: World, before?: () => void): Promise<void> => {
      const at = world.journal.live.map((d) => d.frame.kind).lastIndexOf('text_delta');
      const attempt = world.journal.live[at]!.frame;
      const first = world.journal.live.findIndex(
        ({ frame }) => frame.kind === 'text_delta' && frame.fence === attempt.fence && frame.modelAttempt === attempt.modelAttempt,
      );
      for (const [i, recorded] of world.journal.live.entries()) {
        world.commit(recorded.afterSeq);
        await settle();
        const { frame } = recorded;
        world.bus.publish(i === first ? { ...frame, data: { ...frame.data, answer: 'So far [1]', citations: cited } } : frame);
        await settle();
      }
      before?.();
      world.commit(Number.MAX_SAFE_INTEGER);
      await settle();
    };
    const named = (sink: Sink): unknown[] =>
      sink
        .frames()
        .filter((f) => f.type === 'STATE_DELTA')
        .flatMap((f) => (f['delta'] as Array<Record<string, unknown>>).filter((op) => op['path'] === '/citations').map((op) => op['value']));

    it('one lost before it is cited: neither it nor a word of the answer is in a frame', async () => {
      const world = new World('agent_quick_tool_call', 3, true, cited, []);
      world.openNow.callsFake(only('rec-open'));
      const sink = new Sink();
      const handle = open(world, sink);
      await runCiting(world);
      await handle.done;
      // The end empties the client's copy, as for any answer the chat hides; the saved one follows it.
      expect(named(sink)).to.deep.equal([[]]);
      for (const leak of leaksOf('rec-lost')) expect(sink.body).to.not.include(leak);
      expect(text(sink.frames())).to.not.include('25 days');
      expect(sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
      expect(world.openNow.firstCall.args[0]).to.deep.equal({ orgId: 'org-1', userId: 'user-1', recordIds: ['rec-open', 'rec-lost'] });
    });

    it('one lost after it was cited is not in the closing state, which asks again and repeats no word', async () => {
      const world = new World('agent_quick_tool_call', 3, true, cited, []);
      const sink = new Sink();
      const handle = open(world, sink);
      await runCiting(world, () => world.openNow.callsFake(only('rec-open')));
      await handle.done;
      expect(named(sink)[0]).to.deep.equal(cited);
      expect(named(sink).slice(-2)).to.deep.equal([cited, []]);
      const last = sink.frames().filter((f) => f.type === 'STATE_SNAPSHOT').at(-1)!['snapshot'] as Record<string, unknown>;
      expect(last['answer']).to.equal('');
      expect(JSON.stringify(last)).to.not.include('25 days');
    });

    it('a file or a record the asker sends while a service agent answers is asked about for them', async () => {
      for (const [sent, isShown] of [
        [{}, true],
        [{ attachments: [{ recordId: 'rec-lost' }] }, false],
        [{ recordIds: ['rec-lost'] }, false],
      ] as const) {
        const world = new World('agent_quick_tool_call', 3, true, cited, []);
        world.openNow.callsFake(only('rec-open'));
        const { events } = world.journal;
        const at = events.findIndex((e) => e.type === 'x.pipeshub.answer.finalized');
        const after = events.splice(at);
        const { seq } = after[0]!;
        const read = [{ recordId: 'rec-open' }, { recordId: 'rec-lost' }];
        events.push(
          { ...after[0]!, type: 'x.pipeshub.citations.recorded', data: { asAgent: true, finalResults: read } } as JournalEvent,
          { ...after[0]!, seq: seq + 1, type: 'input.queued', data: { messageSeq: 3, ...sent } } as JournalEvent,
          ...after.map((e) => ({ ...e, seq: e.seq + 2 })),
        );
        const sink = new Sink();
        const handle = open(world, sink);
        world.commit(Number.MAX_SAFE_INTEGER);
        await handle.done;
        const last = sink.frames().filter((f) => f.type === 'STATE_SNAPSHOT').at(-1)!['snapshot'] as Record<string, unknown>;
        expect(last['citations'], JSON.stringify(sent)).to.deep.equal(isShown ? cited : []);
      }
    });

    it('no check answers before the end: no word goes out until then, and the end leaves the places empty', async () => {
      const world = new World('agent_quick_tool_call', 3, true, cited, []);
      world.openNow.rejects(new Error('down'));
      const sink = new Sink();
      const handle = open(world, sink);
      let before = '';
      await runCiting(world, () => (before = text(sink.frames())));
      await handle.done;
      expect(before).to.equal('');
      expect(named(sink).at(-1)).to.deep.equal([{ chunkIndex: 1, unavailable: true }, { chunkIndex: 2, unavailable: true }, cited[2]]);
      expect(sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
    });

    it('with a check of 800 ms no source goes away once it was named', async () => {
      const world = new World('agent_quick_tool_call', 3, true, cited, []);
      let slow = false;
      world.openNow.callsFake(async ({ recordIds }) => {
        if (slow) await new Promise((resolve) => setTimeout(resolve, 800));
        return saidOf(recordIds, recordIds);
      });
      const sink = new Sink();
      const handle = open(world, sink);
      await runCiting(world, () => (slow = true));
      await handle.done;
      for (const list of named(sink)) expect(list).to.deep.equal(cited);
      expect(text(sink.frames())).to.include('25 days');
    }).timeout(10000);

    it('with a check that never answers the stream ends, each word in it once', async () => {
      const whole = new World('agent_quick_tool_call', 3, true, cited, []);
      const wholeSink = new Sink();
      const wholeHandle = open(whole, wholeSink);
      await runCiting(whole);
      await wholeHandle.done;

      const world = new World('agent_quick_tool_call', 3, true, cited, []);
      const sink = new Sink();
      const handle = open(world, sink);
      await runCiting(world, () => world.openNow.returns(new Promise(() => undefined)));
      await handle.done;
      expect(text(sink.frames())).to.equal(text(wholeSink.frames()));
      const last = sink.frames().filter((f) => f.type === 'STATE_SNAPSHOT').at(-1)!['snapshot'] as Record<string, unknown>;
      expect(last['citations']).to.deep.equal([{ chunkIndex: 1, unavailable: true }, { chunkIndex: 2, unavailable: true }, cited[2]]);
    }).timeout(30000);

    it('a stream opened again after the loss repeats nothing of it from what the bus kept', async () => {
      const world = new World('agent_quick_tool_call', 3, true, cited, []);
      await runCiting(world, () => undefined);
      world.openNow.callsFake(only('rec-open'));
      const sink = new Sink();
      await open(world, sink).done;
      for (const leak of leaksOf('rec-lost')) expect(sink.body).to.not.include(leak);
    });
  });

  describe('a source a running answer rests on that its asker can no longer open', () => {
    const CITATIONS = 'x.pipeshub.citations.recorded';
    const READ = 18;
    const ANSWERED = 22;
    let clock: sinon.SinonFakeTimers;
    let closed: string[];
    let sinks: StreamHandle[];
    beforeEach(() => {
      closed = [];
      sinks = [];
      clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] });
    });
    afterEach(() => {
      for (const handle of sinks) handle.close();
      clock.restore();
    });
    const later = async (ms: number) => {
      await clock.tickAsync(ms);
      await settle();
    };
    /** The run's search records what it read in the event after its result. */
    const reading = (data: Record<string, unknown> = {}) => {
      const world = new World('agent_quick_tool_call');
      const at = world.journal.events.findIndex((e) => e.seq === READ);
      world.journal.events[at] = { ...world.journal.events[at]!, type: CITATIONS, data: { callId: 'call-search', knownRecordIds: ['rec-read'], ...data } };
      world.openNow.callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, recordIds.filter((id) => !closed.includes(id)))));
      return world;
    };
    const open = (world: World, over: Partial<Parameters<RunStreamService['open']>[0]> = {}) => {
      const sink = new Sink();
      const handle = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query, ...over }, sink);
      sinks.push(handle);
      return { sink, handle };
    };
    const speaks = async (world: World) => {
      for (const { frame } of world.journal.live.filter((d) => d.frame.kind === 'text_delta')) world.bus.publish(frame);
      await settle();
    };
    const WORDS = /You get 25|paid leave a year/;
    const SUGGESTED = { proposalId: 'dpr_1', definition: { schemaVersion: 1, title: 'MARK-title' } };

    for (const [wait, when] of [[2400, '3 s'], [59_400, 'a minute']] as const) {
      it(`read and never cited, lost 0.6 s after a check passed: no word goes out ${when} after the result, nor in the closing state`, async () => {
        const world = reading();
        const { sink, handle } = open(world);
        world.commit(READ);
        await later(600);
        expect(world.openNow.lastCall.args[0].recordIds).to.deep.equal(['rec-read']);
        closed = ['rec-read'];
        await later(wait);
        await speaks(world);
        world.commit(26);
        await later(6000);
        expect(sink.body).to.not.match(WORDS);
        expect(sink.body).to.not.include('/normalizedAnswer');
        world.commit(Number.MAX_SAFE_INTEGER);
        await later(6000);
        await handle.done;
        const frames = sink.frames();
        for (const { snapshot } of frames.filter((f) => f.type === 'STATE_SNAPSHOT') as unknown as Array<{ snapshot: unknown }>)
          expect(JSON.stringify(snapshot)).to.not.match(WORDS);
        // The end is the saved answer, as the chat judges it.
        expect(frames.at(-1)!.type).to.equal('RUN_FINISHED');
        expect(JSON.stringify(frames.at(-1)!['result'])).to.include('The answer [1] [2].');
      });
    }

    /** A source is closed while a second tool runs; the times count from then. `lagMs`: for how long the check still says it is open. */
    const closedWhileToolRuns = async (named: 'before' | 'after', waits: number, toolMs: number, { lagMs = 0, thinksMs = 0, isSilent = false } = {}) => {
      const NAMED = 'MARK-name';
      const world = new World('agent_quick_tool_call');
      world.openNow.callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, recordIds.filter((id) => !closed.includes(id)))));
      // The chat judges the saved answer by the same sources.
      world.hidden.callsFake(() => Promise.resolve(closed.length > 0));
      const inline = (value: string) => ({
        ref: `inline:${Buffer.from(value).toString('base64')}`,
        hash: `sha256:${createHash('sha256').update(value).digest('hex')}`,
        size: Buffer.byteLength(value),
      });
      const naming = (event: JournalEvent, says: string): JournalEvent => {
        const data = JSON.parse(JSON.stringify(event.data).replaceAll('You get 25 days of paid leave a year.', says)) as Record<string, unknown>;
        if (event.type === 'model.response') data['messageRef'] = inline(JSON.stringify({ text: says, toolCalls: [] }));
        if (event.type === 'message.completed') data['textRef'] = inline(says);
        return { ...event, data };
      };
      const recorded = world.journal.events;
      const cites = (callId: string, id: string): JournalEvent => ({ ...recorded[READ - 1]!, type: CITATIONS, data: { callId, knownRecordIds: [id] } });
      // A second call between the first one's result and the answer: its reply says something and starts a tool.
      const again = recorded.slice(11, 21).map((e) => ({
        ...e,
        data: {
          ...(JSON.parse(
            JSON.stringify(e.data).replaceAll('call-search', 'call-2').replaceAll('t1.0', 't2.0').replaceAll('"modelAttempt":1', '"modelAttempt":2').replaceAll('"turn":2', '"turn":3').replaceAll('"turn":1', '"turn":2'),
          ) as Record<string, unknown>),
          ...(e.type === 'model.response' && {
            messageRef: inline(JSON.stringify({ text: '', toolCalls: [{ id: 'call-2', name: 'goldendocs__search_docs', args: { query: 'paid leave' } }] })),
          }),
        },
      }));
      const answer = recorded.slice(21).map((e) => naming({ ...e, data: JSON.parse(JSON.stringify(e.data).replaceAll('"modelAttempt":2', '"modelAttempt":3').replaceAll('"turn":2', '"turn":3')) as JournalEvent['data'] }, NAMED));
      const events = [
        ...recorded.slice(0, READ), cites('call-search', named === 'before' ? 'rec-read' : 'rec-other'), ...recorded.slice(READ, 21),
        ...again.slice(0, 5), ...again.slice(5, 7), cites('call-2', named === 'after' ? 'rec-read' : 'rec-other'), ...again.slice(7),
        ...answer,
      ].map((e, i) => ({ ...e, seq: i + 1 }));
      recorded.splice(0, recorded.length, ...events);
      const started = events.filter((e) => e.type === 'tool.intent')[1]!.seq;
      const [first] = world.journal.live.filter((d) => d.frame.kind === 'text_delta');
      const says = (modelAttempt: number, words: string, n = 1) =>
        world.bus.publish({ ...first!.frame, modelAttempt, n, data: { text: words, answer: words, citations: [] } });

      const { sink, handle } = open(world);
      world.commit(READ + 1);
      await later(1000);
      world.commit(READ + 5);
      await settle();
      const saysFirst = named === 'before' && !isSilent;
      if (saysFirst) says(2, NAMED);
      for (let i = 0; saysFirst && i < 100 && !sink.body.includes(NAMED); i += 1) await later(100);
      if (saysFirst) expect(sink.body, 'shown while it was open').to.include(NAMED);
      world.commit(started);
      await later(waits);
      if (lagMs === 0) closed = ['rec-read'];
      let at = sink.body.length;
      let ms = 0;
      let takenBack: number | undefined;
      let lastNamed: number | undefined;
      const pass = async (total: number, step = 100) => {
        for (let gone = 0; gone < total; gone += step) {
          await later(step);
          ms += step;
          if (ms >= lagMs) closed = ['rec-read'];
          const more = sink.body.slice(at);
          at = sink.body.length;
          if (more.includes('/answerHidden')) takenBack ??= ms;
          if (more.includes(NAMED)) lastNamed = ms;
        }
      };
      await pass(toolMs);
      world.commit(events.at(-9)!.seq);
      await settle();
      await pass(thinksMs);
      says(3, NAMED);
      await pass(12_000);
      const beforeEnd = lastNamed;
      world.commit(Number.MAX_SAFE_INTEGER);
      await pass(6000);
      await handle.done;
      expect(sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
      return { takenBack, lastNamed, beforeEnd, isShown: beforeEnd !== undefined || saysFirst };
    };

    for (const named of ['before', 'after'] as const)
      for (const toolMs of [600, 99_000])
        it(`closed while a tool runs (${toolMs / 1000} s more), named by a result ${named} that: hidden within 10 s, and nothing later names it`, async () => {
          const seen = [];
          for (const waits of [0, 700, 1900, 3300, 4900]) {
            closed = [];
            seen.push(await closedWhileToolRuns(named, waits, toolMs));
          }
          for (const s of seen) {
            if (s.isShown) expect(s.takenBack, 'ms until it is taken back').to.be.within(1, 10_000);
            expect(s.lastNamed ?? 0, 'ms of the last frame that names it').to.be.at.most(10_000);
          }
        });

    for (const [form, named, ends] of [
      ['ended just before it was closed', 'before', [0]],
      ['ran as it was closed', 'after', [1000, 2000, 3600]],
    ] as const)
      it(`the search that found it ${form}, then the closing answer: it never names it`, async () => {
        for (const toolMs of ends)
          for (const thinksMs of [0, 700, 5000, 20_000, 100_000]) {
            closed = [];
            const { isShown } = await closedWhileToolRuns(named, 100, toolMs, { thinksMs, isSilent: true });
            expect(isShown, `the tool ended after ${toolMs} ms, the answer came ${thinksMs} ms later`).to.equal(false);
          }
      });

    for (const lagMs of [1000, 3000, 5000])
      it(`closed, then a search returns it and the check still says yes for ${lagMs / 1000} s, then the closing answer: nothing names it 10 s after`, async () => {
        const seen = [];
        for (const toolMs of [600, lagMs - 100, lagMs + 600]) {
          closed = [];
          seen.push({ toolMs, ...(await closedWhileToolRuns('after', 1900, toolMs, { lagMs })) });
        }
        for (const s of seen) {
          if (s.isShown) expect(s.takenBack, 'ms until it is taken back').to.be.within(1, 10_000);
          expect(s.lastNamed ?? 0, 'ms of the last frame that names it').to.be.at.most(10_000);
        }
      });

    it('cited, then 30 s without a frame: its place is empty within one interval, and no word follows', async () => {
      const world = new World('agent_quick_tool_call');
      world.openNow.callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, recordIds.filter((id) => !closed.includes(id)))));
      const { sink } = open(world);
      world.commit(READ);
      const [first, second] = world.journal.live.filter((d) => d.frame.kind === 'text_delta');
      const cited = [recordCitation('rec-open', 1), recordCitation('rec-lost', 2)];
      world.bus.publish({ ...first!.frame, data: { ...first!.frame.data, answer: 'So far [1]', citations: cited } });
      await settle();
      expect(sink.body).to.include('NAME-rec-lost');
      closed = ['rec-lost'];
      const from = sink.body.length;
      await later(5000);
      const asked = world.openNow.callCount;
      const frames = parseSse(sink.body.slice(from)).map((f) => f.frame);
      expect(frames.map((f) => f['delta'])).to.deep.equal([[{ op: 'replace', path: '/citations', value: [cited[0], { chunkIndex: 2, unavailable: true }] }, TAKE_BACK]]);
      const said = sink.body.length;
      await later(25_000);
      world.bus.publish(second!.frame);
      await later(1000);
      expect(sink.body.slice(said)).to.not.match(/event: (?!HEARTBEAT)/);
      expect(world.openNow.callCount, 'a lost answer is not asked about').to.equal(asked);
    });

    it('what the model asks of a tool goes out while nothing is lost, and no more after the loss', async () => {
      for (const lost of [false, true]) {
        closed = [];
        const world = reading();
        // Its second reply asks a tool again: the events of its first one, up to the call's start, with another input.
        const message = JSON.stringify({ text: '', toolCalls: [{ id: 'call-2', name: 'goldendocs__search_docs', args: { query: 'MARK-input' } }] });
        const messageRef = {
          ref: `inline:${Buffer.from(message).toString('base64')}`,
          hash: `sha256:${createHash('sha256').update(message).digest('hex')}`,
          size: Buffer.byteLength(message),
        };
        const again = world.journal.events
          .filter((e) => e.seq >= 12 && e.seq <= 15)
          .map((e) => ({
            ...e,
            seq: e.seq + 10,
            data: {
              ...(JSON.parse(JSON.stringify(e.data).replaceAll('call-search', 'call-2').replaceAll('paid leave', 'MARK-input').replaceAll('t1.0', 't2.0')) as Record<string, unknown>),
              ...(e.type === 'model.response' && { messageRef }),
            },
          }));
        world.journal.events.splice(world.journal.events.findIndex((e) => e.seq === ANSWERED), world.journal.events.length, ...again);
        const { sink } = open(world);
        world.commit(READ);
        if (lost) closed = ['rec-read'];
        await later(5000);
        world.commit(25);
        await later(1000);
        expect(sink.body.includes('MARK-input'), `lost: ${String(lost)}`).to.equal(!lost);
      }
    });

    it('nothing lost: every word once and in order, whenever the first one comes', async () => {
      const world = reading();
      const { sink, handle } = open(world);
      world.commit(READ);
      await later(60_000);
      await speaks(world);
      world.commit(Number.MAX_SAFE_INTEGER);
      await handle.done;
      expect(text(sink.frames())).to.equal('You get 25 days of paid leave a year.');
      const asked = world.openNow.callCount;
      await later(60_000);
      expect(world.openNow.callCount, 'nothing is asked once the stream has ended').to.equal(asked);
    });

    for (const when of ['its first read', 'the read after a hold', 'a read of what came later'] as const) {
      it(`a client that leaves while ${when} waits for a check leaves nothing followed`, async () => {
        const world = reading();
        let reader!: RunJournalReader;
        const service = world.anotherNode((shared) => (reader = shared));
        const followsBus = sinon.spy(world.bus, 'follow');
        const spawned = world.journal.events.findIndex((e) => e.seq === 20);
        world.journal.events[spawned] = { ...world.journal.events[spawned]!, type: 'child.spawned', writer: 'node', data: { childRunId: 'run-child', invocationId: 't1.0', taskId: 'research', grantDigest: `sha256:${'a'.repeat(64)}` } };
        let answer: () => void = () => undefined;
        const waits = () =>
          world.openNow.callsFake(({ recordIds }) => new Promise((resolve) => (answer = () => resolve(saidOf(recordIds, recordIds)))));
        const all = ({ recordIds }: { recordIds: readonly string[] }) => Promise.resolve(saidOf(recordIds, recordIds));
        world.store(READ);
        if (when === 'its first read') waits();
        if (when === 'the read after a hold') world.openNow.rejects(new Error('down'));
        const sink = new Sink();
        const handle = service.open({ run: world.run, audience: 'owner', title: world.journal.query }, sink);
        sinks.push(handle);
        await later(when === 'its first read' ? 100 : 3000);
        if (when === 'the read after a hold') {
          expect(sink.body).to.include('/answerHidden');
          // The clock's check answers, and the read it opens waits for its own.
          world.openNow.callsFake(all);
          const read = sinon.stub(world.bus, 'read').callsFake(async () => {
            await new Promise<void>((resolve) => (answer = resolve));
            return { deltas: [], cursor: '' };
          });
          await later(30_000);
          expect(read.called, 'it reads again').to.equal(true);
        }
        if (when === 'a read of what came later') {
          waits();
          world.commit(20);
          await later(100);
        }
        handle.close();
        await handle.done;
        const followed = followsBus.callCount;
        answer();
        await later(100);
        expect([world.tail.watching, reader.following], 'the journal').to.deep.equal([0, 0]);
        expect(followsBus.callCount, 'the bus').to.equal(followed);
        expect(clock.countTimers()).to.equal(0);
      });
    }

    for (const how of ['fails', 'hangs'] as const) {
      const breaks = (world: World) => {
        if (how === 'fails') world.openNow.rejects(new Error('down'));
        else world.openNow.returns(new Promise(() => undefined));
      };

      it(`a check that ${how} for a while: the words wait, and all of them follow once it answers`, async () => {
        const world = reading();
        const { sink } = open(world);
        world.commit(READ);
        await later(3000);
        breaks(world);
        await speaks(world);
        await later(12_000);
        expect(sink.body).to.not.match(WORDS);
        world.openNow.callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, recordIds)));
        await later(31_000);
        expect(text(sink.frames())).to.equal('You get 25 days of paid leave a year.');
      });

      it(`a check that ${how} until the run ends: the stream ends too, no word before its saved end`, async () => {
        const world = reading();
        const { sink, handle } = open(world);
        world.commit(READ);
        await later(3000);
        breaks(world);
        await speaks(world);
        world.hidden.resolves(true);
        world.commit(Number.MAX_SAFE_INTEGER);
        await later(12_000);
        await handle.done;
        expect(sink.body).to.not.match(WORDS);
        expect(sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
      });
    }

    it('the first check that answers after a pause says that a source is closed: what waited is left out', async () => {
      const world = reading();
      const { sink } = open(world);
      world.commit(READ);
      await later(3000);
      world.openNow.rejects(new Error('down'));
      await speaks(world);
      await later(6000);
      world.openNow.callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, [])));
      await later(31_000);
      expect(sink.body).to.not.match(WORDS);
      expect(sink.body).to.include('/answerHidden');
    });

    it('too much waits for a check: it is left out, even once one answers, and the run ends with its saved answer', async () => {
      const world = reading();
      const { sink, handle } = open(world);
      world.commit(READ);
      await later(3000);
      world.openNow.rejects(new Error('down'));
      await speaks(world);
      await later(6000);
      const [delta] = world.journal.live.filter((d) => d.frame.kind === 'text_delta');
      for (let n = 0; n < 5; n += 1)
        world.bus.publish({ ...delta!.frame, data: { ...delta!.frame.data, answer: 'long'.repeat(16 * 1024) } });
      await settle();
      world.openNow.callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, recordIds)));
      const asked = world.openNow.callCount;
      await later(60_000);
      expect(world.openNow.callCount).to.equal(asked);
      expect(sink.body).to.not.match(WORDS).and.to.not.include('longlong');
      world.commit(Number.MAX_SAFE_INTEGER);
      await later(6000);
      await handle.done;
      expect(sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
    });

    it('a run stopped during a pause ends its stream at once', async () => {
      const world = reading();
      const { sink, handle } = open(world);
      world.commit(READ);
      await later(3000);
      world.openNow.rejects(new Error('down'));
      await speaks(world);
      await later(6000);
      world.commit(Number.MAX_SAFE_INTEGER);
      await later(100);
      await handle.done;
      expect(sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
    });

    it('what the run was given as history counts from its start', async () => {
      const world = new World('agent_quick_final_answer');
      world.openNow.callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, [])));
      const { sink, handle } = open(world, { run: { ...world.run, sourcesGiven: { recordIds: ['rec-old'], complete: true } } as HarnessRun });
      await world.runWorker();
      await later(6000);
      await handle.done;
      expect(text(sink.frames())).to.equal('');
      expect(world.openNow.firstCall.args[0].recordIds).to.deep.equal(['rec-old']);
    });

    it('what a service agent read stops nothing, and nothing is asked', async () => {
      closed = ['rec-read'];
      const world = reading({ asAgent: true });
      const { sink } = open(world);
      world.commit(READ);
      await later(20_000);
      await speaks(world);
      expect(world.openNow.callCount).to.equal(0);
      expect(sink.body).to.match(WORDS);
    });

    it('a source closed to someone else stops nothing: it is asked for the asker alone', async () => {
      const world = reading();
      world.openNow.callsFake(({ userId, recordIds }) => Promise.resolve(saidOf(recordIds, userId === 'user-1' ? recordIds : [])));
      const { sink } = open(world);
      world.commit(READ);
      await later(20_000);
      await speaks(world);
      expect(new Set(world.openNow.args.map(([asked]) => asked.userId))).to.deep.equal(new Set(['user-1']));
      expect(sink.body).to.match(WORDS);
    });

    it('a reload and a second tab during the silence show nothing written since, nor before', async () => {
      const world = reading();
      const first = open(world);
      world.commit(READ);
      await later(100);
      await speaks(world);
      expect(first.sink.body).to.match(WORDS);
      const cut = parseSse(first.sink.body).at(-1)!.id!;
      closed = ['rec-read'];
      world.commit(ANSWERED + 1);
      await later(5000);
      const again = [open(world), open(world, { lastEventId: cut })];
      await later(6000);
      for (const { sink } of again) expect(sink.body).to.not.match(WORDS);
      await speaks(world);
      for (const { sink } of again) expect(sink.body).to.not.match(WORDS);
    });

    describe('opened again while the check of its sources can not be made', () => {
      const all = ({ recordIds }: { recordIds: readonly string[] }) => Promise.resolve(saidOf(recordIds, recordIds));
      const marks = (sink: Sink) =>
        sink
          .frames()
          .flatMap((f) => (f.type === 'STATE_DELTA' ? (f['delta'] as Array<Record<string, unknown>>) : []))
          .filter((op) => op['path'] === '/answerHidden');
      const SAID = { op: 'add', path: '/answerHidden', value: { redacted: true, reason: 'access_check_unavailable' } };
      const breaks = {
        fails: (world: World) => world.openNow.rejects(new Error('down')),
        hangs: (world: World) => world.openNow.returns(new Promise(() => undefined)),
        'gives no answer': (world: World) => world.openNow.resolves({ open: new Set(), denied: new Set() }),
      };
      /** A first tab that shows words, and what the check does from then on. */
      const spoken = async (how: keyof typeof breaks) => {
        const world = reading();
        const first = open(world);
        world.commit(READ);
        await later(100);
        await speaks(world);
        expect(first.sink.body).to.match(WORDS);
        breaks[how](world);
        return { world, first };
      };

      for (const how of ['fails', 'hangs', 'gives no answer'] as const) {
        it(`${how}: a reload and a second tab say so and show nothing, then all of it once the check answers`, async () => {
          const { world, first } = await spoken(how);
          const cut = parseSse(first.sink.body).find((f) => f.frame.type === 'TEXT_MESSAGE_CONTENT')!.id!;
          const reload = open(world);
          const resumed = open(world, { lastEventId: cut });
          await later(20_000);
          for (const { sink } of [reload, resumed]) {
            expect(sink.body).to.not.match(WORDS).and.to.not.include('TOOL_CALL');
            expect(marks(sink)).to.deep.equal([SAID]);
          }
          world.openNow.callsFake(all);
          await later(30_000);
          for (const { sink } of [reload, resumed]) expect(marks(sink)).to.deep.equal([SAID, { op: 'remove', path: '/answerHidden' }]);
          expect(text(reload.sink.frames())).to.equal('You get 25 days of paid leave a year.');
          const before = parseSse(first.sink.body.replace(/^:.*\n\n/gm, ''));
          const had = text(before.slice(0, before.findIndex((f) => f.id === cut) + 1).map((f) => f.frame));
          expect(had + text(resumed.sink.frames())).to.equal('You get 25 days of paid leave a year.');
          world.commit(Number.MAX_SAFE_INTEGER);
          await later(100);
          await reload.handle.done;
          expect(reload.sink.frames().filter((f) => f.type === 'RUN_STARTED')).to.have.length(1);
          expect(reload.sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
        });
      }

      it('a stream already open waits meanwhile, and one opened again from where it stood is told why once more', async () => {
        const { world, first } = await spoken('fails');
        const held = open(world);
        await later(100);
        const again = open(world, { lastEventId: parseSse(held.sink.body).at(-1)!.id! });
        const ends = first.sink.frames().filter((f) => f.type === 'TEXT_MESSAGE_END').length;
        await later(6000);
        world.commit(ANSWERED + 1);
        await later(6000);
        expect(first.sink.body).to.not.include('/answerHidden');
        expect(first.sink.frames().filter((f) => f.type === 'TEXT_MESSAGE_END')).to.have.length(ends);
        world.openNow.callsFake(all);
        await later(30_000);
        expect(first.sink.frames().filter((f) => f.type === 'TEXT_MESSAGE_END')).to.have.length.greaterThan(ends);
        expect(marks(again.sink)[0]).to.deep.equal(SAID);
        expect(text(again.sink.frames())).to.equal('You get 25 days of paid leave a year.');
      });

      it('shown after all and hidden at its end, its closing state repeats no word', async () => {
        const { world } = await spoken('fails');
        const { sink, handle } = open(world);
        await later(100);
        world.openNow.callsFake(all);
        await later(30_000);
        world.commit(26);
        await later(100);
        expect(sink.body).to.match(WORDS);
        const from = sink.body.length;
        world.hidden.resolves(true);
        world.commit(Number.MAX_SAFE_INTEGER);
        await later(100);
        await handle.done;
        expect(sink.body.slice(from)).to.include('event: STATE_SNAPSHOT').and.to.not.match(WORDS);
      });

      it('a check that then says a source is closed shows nothing of it', async () => {
        const { world } = await spoken('fails');
        const { sink } = open(world);
        await later(100);
        closed = ['rec-read'];
        world.openNow.callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, [])));
        await later(10_000);
        await speaks(world);
        expect(sink.body).to.not.match(WORDS).and.to.not.include('TOOL_CALL');
        // What a page that came back still shows of it goes too.
        expect(marks(sink)).to.deep.equal([SAID, { op: 'remove', path: '/answerHidden' }, TAKE_BACK]);
      });

      for (const hidden of [false, true]) {
        it(`its run ends before a check answers: the chat's judgement of the answer decides (hidden: ${String(hidden)})`, async () => {
          const { world } = await spoken('fails');
          const { sink, handle } = open(world);
          await later(100);
          world.hidden.resolves(hidden);
          world.commit(Number.MAX_SAFE_INTEGER);
          await later(6000);
          await handle.done;
          expect(WORDS.test(sink.body)).to.equal(!hidden);
          expect(marks(sink)).to.have.length(2);
          expect(sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
        });
      }

      it('a source only its live words cite is checked too before they show', async () => {
        const world = new World('agent_quick_tool_call');
        world.commit(READ);
        const [delta] = world.journal.live.filter((d) => d.frame.kind === 'text_delta');
        world.bus.publish({ ...delta!.frame, data: { ...delta!.frame.data, answer: 'So far [1]', citations: [recordCitation('rec-new', 1)] } });
        breaks.fails(world);
        const { sink, handle } = open(world);
        await later(6000);
        expect(sink.body).to.not.match(WORDS).and.to.not.include('So far');
        expect(marks(sink)).to.deep.equal([SAID]);
        world.openNow.callsFake(all);
        await later(30_000);
        expect(sink.body).to.include('NAME-rec-new');
        handle.close();
      });
    });

    describe('the run waits on a card, is suspended, and goes on in a new attempt', () => {
      const ASKED = 19;
      const SUSPENDED = 20;
      const RESUMED = 23;
      const IX = 'ix.approve.t1.0';
      /** The run read two files; the card opens, the run is suspended, answered, and claimed again to write its answer. */
      const parked = () => {
        const world = reading({ knownRecordIds: ['rec-read', 'rec-open'] });
        const { events } = world.journal;
        const at = events.findIndex((e) => e.seq === ASKED);
        const base = events[at]!;
        const node = (seq: number, type: string, data: Record<string, unknown>, fence = 1) => ({ ...base, seq, type, writer: 'node' as const, fence, data });
        const rest = events.slice(at).map((e) => ({ ...e, seq: e.seq + RESUMED - ASKED + 1, fence: 2 }));
        events.splice(
          at,
          events.length,
          { ...base, type: 'interaction.requested', data: { interactionId: IX, kind: 'approval' } },
          node(SUSPENDED, 'run.suspended', { reason: 'approval', interactionId: IX }),
          node(21, 'interaction.resolved', { interactionId: IX, decision: 'approved', by: 'p_user', channel: 'web' }),
          node(22, 'run.resumed', { cause: 'resolved' }),
          node(RESUMED, 'run.claimed', { attempt: 2, fence: 2, leaseMs: 30_000 }, 2),
          ...rest,
        );
        return world;
      };
      const NEW = /You get 25|paid leave a year|So far|NAME-rec-/;
      /** The new attempt's words, citing both files, as they stream and as they are journalled, up to the run's end. */
      const goesOn = async (world: World) => {
        world.commit(RESUMED);
        await later(100);
        for (const { frame } of world.journal.live.filter((d) => d.frame.kind === 'text_delta'))
          world.bus.publish({ ...frame, fence: 2, data: { ...frame.data, answer: 'So far [1]', citations: [recordCitation('rec-read', 1), recordCitation('rec-open', 2)] } });
        await later(6000);
        world.commit(31);
        await later(6000);
      };
      const paused = (world: World) => ({ run: { ...world.run, status: 'paused', suspendedFor: 'approval' } as HarnessRun });

      it('nothing lost: the new attempt is written out, and its sources are asked about while the run is suspended', async () => {
        const world = parked();
        const { sink } = open(world);
        world.commit(SUSPENDED);
        await later(100);
        const asked = world.openNow.callCount;
        await later(60_000);
        expect(world.openNow.callCount - asked).to.equal(12);
        await goesOn(world);
        expect(text(sink.frames())).to.equal('You get 25 days of paid leave a year.');
        expect(sink.body).to.include('NAME-rec-read');
      });

      for (const isLost of [true, false]) {
        it(`answered right after a check, with no result of a call before the next words: ${isLost ? 'a source closed since stops them' : 'they go on'}`, async () => {
          const world = parked();
          const { sink } = open(world);
          world.commit(SUSPENDED);
          await later(60_000);
          if (isLost) closed = ['rec-read'];
          world.commit(RESUMED);
          await settle();
          for (const { frame } of world.journal.live.filter((d) => d.frame.kind === 'text_delta')) world.bus.publish({ ...frame, fence: 2 });
          await settle();
          expect(WORDS.test(sink.body)).to.equal(!isLost);
        });
      }

      it('lost while it is suspended: a page open from the start, one opened beside the card and one opened after say nothing new', async () => {
        const world = parked();
        const start = open(world);
        world.commit(ASKED);
        await later(1000);
        expect(start.sink.body).to.include('TOOL_CALL_RESULT');
        closed = ['rec-read'];
        world.commit(SUSPENDED);
        await later(5000);
        const from = start.sink.body.length;
        const beside = open(world, paused(world));
        await later(300_000);
        await goesOn(world);
        const after = [open(world), open(world, { lastEventId: parseSse(start.sink.body.replace(/^:.*\n\n/gm, '')).at(-1)!.id! })];
        await later(6000);
        expect(start.sink.body.slice(from)).to.not.match(NEW).and.to.not.include('/citations').and.to.not.include('/normalizedAnswer');
        for (const { sink } of [beside, ...after]) expect(sink.body).to.not.match(NEW).and.to.not.include('TOOL_CALL').and.to.not.include('/citations');
        world.commit(Number.MAX_SAFE_INTEGER);
        await later(6000);
        for (const { sink } of [start, beside, ...after]) {
          const states = sink.frames().filter((f) => f.type === 'STATE_SNAPSHOT');
          expect(JSON.stringify(states)).to.not.match(NEW);
          expect(sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
        }
      });

      for (const audience of ['slack', 'external'] as const) {
        /** The stream ended at the card with its link, and holds nothing of the answer. */
        const handedOff = async ({ sink, handle }: ReturnType<typeof open>) => {
          await handle.done;
          const last = sink.frames().at(-1)!;
          expect(last.type).to.equal('RUN_FINISHED');
          const { meta } = last['result'] as { meta: Record<string, unknown> };
          expect(meta['awaiting']).to.equal('approval');
          expect(meta['link']).to.match(/conversationId=/);
          expect(sink.body).to.not.match(NEW);
        };

        for (const when of ['before it is opened', 'while its first read is held'] as const) {
          it(`${audience}: no check answers from its first read, suspended ${when}: it ends at the card`, async () => {
            const world = parked();
            world.openNow.rejects(new Error('down'));
            world.commit(when === 'before it is opened' ? SUSPENDED : READ);
            const opened = open(world, { audience });
            await later(6000);
            if (when !== 'before it is opened') {
              expect(opened.sink.ended).to.equal(false);
              world.commit(SUSPENDED);
              await later(100);
            }
            await handedOff(opened);
          });
        }

        /** Its answer is lost before the run asks for approval. */
        const lostBefore = async (world: World) => {
          const opened = open(world, { audience });
          world.commit(READ);
          await later(1000);
          closed = ['rec-read'];
          await later(6000);
          return opened;
        };

        it(`${audience}: lost before it asks: it still ends at the card, naming nothing of it`, async () => {
          const world = parked();
          const opened = await lostBefore(world);
          world.commit(SUSPENDED);
          await later(6000);
          await handedOff(opened);
          expect((opened.sink.frames().at(-1)!['result'] as { meta: Record<string, unknown> }).meta['waitingOn']).to.deep.equal([]);
        });

        it(`${audience}: lost, then approved before the stream reads on, not claimed yet: it reads on to the run's end`, async () => {
          const world = parked();
          const { sink, handle } = await lostBefore(world);
          world.commit(RESUMED - 1);
          await later(6000);
          expect(sink.ended).to.equal(false);
          world.commit(Number.MAX_SAFE_INTEGER);
          await later(6000);
          await handle.done;
          expect(sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
          expect(sink.body).to.not.include('"awaiting"');
        });

        it(`${audience}: lost, suspended and then stopped in one read: it ends as a stopped run does`, async () => {
          const world = parked();
          const { events } = world.journal;
          const at = events.findIndex((e) => e.seq === SUSPENDED) + 1;
          events.splice(at, events.length, { ...events[at]!, type: 'run.cancelled', data: { by: 'user' } });
          const { sink, handle } = await lostBefore(world);
          world.commit(Number.MAX_SAFE_INTEGER);
          await later(6000);
          await handle.done;
          expect(sink.ended).to.equal(true);
          expect(sink.body).to.not.include('"awaiting"');
        });

        for (const state of ['nothing lost', 'lost'] as const) {
          for (const after of [0, 100, 3000]) {
            it(`${audience}: ${state}, approved ${after} ms after the card: ${after === 0 ? 'it reads on, and the answer comes once' : 'it had ended at the card, and says no more'}`, async () => {
              const world = parked();
              const opened = state === 'lost' ? await lostBefore(world) : open(world, { audience });
              const { sink, handle } = opened;
              world.commit(SUSPENDED);
              if (after > 0) await later(after);
              // With its sources checked, the stream ends at the card at once.
              expect(sink.ended).to.equal(after > 0);
              if (after > 0) await handedOff(opened);
              const said = sink.body;
              await goesOn(world);
              if (state === 'lost') world.hidden.resolves(true);
              world.commit(Number.MAX_SAFE_INTEGER);
              await later(6000);
              await handle.done;
              if (after > 0) {
                expect(sink.body).to.equal(said);
                return;
              }
              const frames = sink.frames();
              expect(sink.body).to.not.include('"awaiting"');
              expect(frames.filter((f) => f.type === 'RUN_FINISHED')).to.have.length(1);
              expect(JSON.stringify(frames.at(-1))).to.include('The answer [1] [2].');
              if (audience === 'slack') expect(text(frames)).to.equal(state === 'lost' ? '' : 'You get 25 days of paid leave a year.');
              if (state === 'lost') expect(JSON.stringify(frames.slice(0, -1))).to.not.match(NEW);
            });
          }
        }

        for (const what of ['of the sources', 'of the saved chat'] as const) describe(`${audience}: the card waits in the stream for a slow check ${what}`, () => {
          const SLOW = 3000;
          /** One read brings the tool's result and the card; the check that result starts, or the one of what the hand-off shows, takes `SLOW`. */
          const waiting = async () => {
            const world = parked();
            const opened = open(world, { audience });
            world.commit(10);
            await later(100);
            const slowly = () => new Promise((resolve) => setTimeout(resolve, SLOW));
            if (what === 'of the saved chat') world.view = (_viewer, conversation) => slowly().then(() => conversation);
            else world.openNow.callsFake(async ({ recordIds }) => {
              await slowly();
              return saidOf(recordIds, recordIds.filter((id) => !closed.includes(id)));
            });
            world.commit(SUSPENDED);
            await later(100);
            expect(opened.sink.ended).to.equal(false);
            return { world, opened };
          };

          for (const isLost of [false, true]) {
            it(`approved and over by then${isLost ? ', a source closed' : ''}: it reads on, and the answer comes once`, async () => {
              const { world, opened } = await waiting();
              const { sink, handle } = opened;
              if (isLost) closed = ['rec-read'];
              world.hidden.resolves(isLost);
              world.commit(Number.MAX_SAFE_INTEGER);
              await later(20_000);
              await handle.done;
              const frames = sink.frames();
              expect(sink.body).to.not.include('"awaiting"');
              expect(frames.filter((f) => f.type === 'RUN_FINISHED')).to.have.length(1);
              expect(JSON.stringify(frames.at(-1))).to.include('The answer [1] [2].');
              if (audience === 'slack') expect(text(frames)).to.equal(isLost ? '' : 'You get 25 days of paid leave a year.');
              if (isLost) expect(JSON.stringify(frames.slice(0, -1))).to.not.match(NEW);
            });
          }

          for (const isDown of [false, true]) {
            it(`still not decided${isDown ? ', and the journal can not be read then' : ''}: it ends at the card`, async () => {
              const { world, opened } = await waiting();
              if (isDown) world.unreadable.add(world.run.runId);
              // The card waits for a check of its own after the one that came with the result.
              await later(2 * SLOW);
              await handedOff(opened);
            });
          }
        });

        it(`${audience}: suspended while no check answers: what waited is left out and it ends at the card`, async () => {
          const world = parked();
          const opened = open(world, { audience });
          world.commit(READ);
          await later(3000);
          world.openNow.rejects(new Error('down'));
          await speaks(world);
          await later(6000);
          expect(opened.sink.ended).to.equal(false);
          world.commit(SUSPENDED);
          await later(6000);
          await handedOff(opened);
        });

        it(`${audience}: suspended while no check answers and going on in the same read: no word before its end, though a check answers and a sub-agent's journal can't be read`, async () => {
          const world = parked();
          const { events } = world.journal;
          const at = events.findIndex((e) => e.seq === RESUMED + 1);
          events[at] = { ...events[at]!, type: 'child.spawned', writer: 'node', data: { childRunId: 'run-child', invocationId: 't1.0', taskId: 'research', grantDigest: `sha256:${'a'.repeat(64)}` } };
          const { sink, handle } = open(world, { audience });
          world.commit(READ);
          await later(3000);
          world.openNow.rejects(new Error('down'));
          await speaks(world);
          await later(6000);
          // The look that waits for the card reads the first; the stream reads both.
          world.commit(SUSPENDED);
          world.commit(RESUMED);
          await later(100);
          expect(sink.ended).to.equal(false);
          world.unreadable.add('run-child');
          world.openNow.callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, recordIds)));
          await goesOn(world);
          await later(31_000);
          expect(sink.body).to.not.match(NEW);
          world.hidden.resolves(true);
          world.commit(Number.MAX_SAFE_INTEGER);
          await later(6000);
          await handle.done;
          const frames = sink.frames();
          expect(frames.at(-1)!.type).to.equal('RUN_FINISHED');
          expect(JSON.stringify(frames.at(-1))).to.not.include('"awaiting"');
          expect(JSON.stringify(frames.slice(0, -1))).to.not.match(NEW);
        });
      }

      it('lost while it is suspended and nobody watches: a page opened then, or once it goes on, says nothing', async () => {
        for (const when of ['suspended', 'claimed again'] as const) {
          const world = parked();
          const before = open(world);
          world.commit(SUSPENDED);
          await later(1000);
          before.handle.close();
          closed = ['rec-read'];
          const asked = world.openNow.callCount;
          await later(300_000);
          expect(world.openNow.callCount, 'no stream, no check').to.equal(asked);
          const opened = when === 'suspended' ? open(world, paused(world)) : undefined;
          await later(100);
          await goesOn(world);
          const { sink } = opened ?? open(world);
          await later(6000);
          expect(sink.body, when).to.not.match(NEW).and.to.not.include('TOOL_CALL').and.to.not.include('/citations');
          closed = [];
        }
      });

      it('a question card that is answered in a new run: what the run before it read is given to that one and counts', async () => {
        const row = (_id: string, over: Record<string, unknown>) => ({ _id, senderId: undefined, ...over });
        // The card's row cites nothing: it is judged by what its run read.
        const rows = [
          row('q', { messageType: 'user_query', content: 'q' }),
          row('card', { messageType: 'bot_response', content: '', citations: [], sourcesRead: { recordIds: ['rec-read'], complete: true } }),
        ];
        const sourcesGiven = await sourcesGivenBy(viewerOf('user-1', 'org-1'), rows, rows, { ownerId: 'user-1' });
        expect(sourcesGiven.recordIds).to.deep.equal(['rec-read']);
        const world = new World('agent_quick_final_answer');
        world.openNow.callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, recordIds.filter((id) => !closed.includes(id)))));
        const run = { ...world.run, sourcesGiven } as HarnessRun;
        const start = open(world, { run });
        await later(100);
        closed = ['rec-read'];
        await later(5000);
        await world.runWorker();
        await later(6000);
        await start.handle.done;
        expect(text(start.sink.frames())).to.equal('');
        expect(start.sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
      });
    });

    it('what a child run read counts for the answer it goes into', async () => {
      const world = reading({ knownRecordIds: ['rec-own'] });
      const spawned = world.journal.events.findIndex((e) => e.seq === 10);
      const base = world.journal.events[spawned]!;
      world.journal.events[spawned] = { ...base, type: 'child.spawned', writer: 'node', data: { childRunId: 'run-child', invocationId: 't1.0', taskId: 'research', grantDigest: `sha256:${'a'.repeat(64)}` } };
      world.visible.push({ ...base, streamId: 'run-child', runId: 'run-child', seq: 1, type: CITATIONS, data: { callId: 'c', knownRecordIds: ['rec-child'] } });
      const { sink } = open(world);
      world.commit(READ);
      await later(100);
      expect(new Set(world.openNow.lastCall.args[0].recordIds)).to.deep.equal(new Set(['rec-own', 'rec-child']));
      closed = ['rec-child'];
      await later(5000);
      await speaks(world);
      expect(sink.body).to.not.match(WORDS);
    });

    describe("a job's own stream follows the request it belongs to", () => {
      const REQUEST = 'run-request';
      let request: HarnessRun | null;
      let isDown: boolean;
      /** Counts down with each read of the request; the one that brings it to 0 fails. */
      let failsIn: number;
      let answerShown: boolean;
      /** The chat can't check the request's answer now. */
      let isUnconfirmed: boolean;
      /** What the next read of the request, or of its answer, waits for. */
      let slow: { request?: Promise<void>; answer?: Promise<void> };
      const once = async (what: keyof typeof slow) => {
        const wait = slow[what];
        slow[what] = undefined;
        await wait;
      };
      /** The run is a job of a request that read `rec-request` and was given `rec-given`. */
      const jobOf = (status: HarnessRun['status'] = 'running') => {
        const world = reading();
        const base = world.journal.events[0]!;
        const read = (seq: number, recordId: string) => {
          world.visible.push({ ...base, streamId: REQUEST, runId: REQUEST, seq, type: CITATIONS, data: { callId: 'c', knownRecordIds: [recordId] } });
        };
        read(1, 'rec-request');
        answerShown = true;
        isUnconfirmed = false;
        slow = {};
        isDown = false;
        failsIn = 0;
        request = { ...world.run, runId: REQUEST, status, sourcesGiven: { recordIds: ['rec-given'], complete: true } } as HarnessRun;
        world.ownRuns = new OwnRunViews(
          {
            get: async (_org, runId) => {
              failsIn -= 1;
              if (isDown || failsIn === 0) throw new Error('down');
              const found = runId === REQUEST ? request : null;
              await once('request');
              return found;
            },
          },
          () => async ({ answers }) => {
            const runIds = new Set(answers.map((a) => a.runId));
            const isShown = answerShown;
            await once('answer');
            if (isUnconfirmed) return { shown: new Set(), absent: new Set(), unconfirmed: runIds };
            return { shown: isShown ? runIds : new Set(), absent: new Set() };
          },
          {
            readJournal: async ({ runId }, after) => world.visible.filter((e) => e.runId === runId && e.seq > after),
            check: () => (asked) => world.openNow(asked),
          },
        );
        const run = { ...world.run, status: 'running', parent: { runId: REQUEST, invocationId: 't1.0', depth: 1 } } as HarnessRun;
        // The service took its reader as it was made.
        const service = world.anotherNode();
        const watch = (over: Partial<HarnessRun> = {}, lastEventId?: string) => {
          const sink = new Sink();
          const handle = service.open({ run: { ...run, ...over }, audience: 'owner', title: 'job', ...(lastEventId !== undefined && { lastEventId }) }, sink);
          sinks.push(handle);
          return { sink, handle };
        };
        return { world, watch, read };
      };

      for (const id of ['rec-request', 'rec-given']) {
        it(`the job goes on and only ${id} of its request is closed: no word, no goal, then and afterwards`, async () => {
          const { world, watch } = jobOf();
          const query = String(world.run.input?.query);
          expect(query).to.not.equal('');
          const before = watch();
          world.commit(READ);
          await later(100);
          expect(before.sink.body).to.include(JSON.stringify(query));
          closed = [id];
          await later(5000);
          const after = watch();
          await later(100);
          const from = before.sink.body.length;
          await speaks(world);
          world.commit(ANSWERED);
          await later(6000);
          expect(before.sink.body.slice(from)).to.not.match(WORDS);
          expect(after.sink.body).to.not.match(WORDS).and.to.not.include(JSON.stringify(query)).and.to.not.include('TOOL_CALL');
        });
      }

      for (const [status, isShown] of [['running', true], ['running', false], ['completed', true], ['completed', false]] as const) {
        it(`the job has ended, its request is ${status}: ${isShown ? 'all of it' : 'no word'} when ${status === 'running' ? 'its sources are' : 'its answer is'} ${isShown ? 'open' : 'not'}`, async () => {
          const { world, watch } = jobOf(status);
          answerShown = isShown;
          if (status === 'running' && !isShown) closed = ['rec-request'];
          world.commit(Number.MAX_SAFE_INTEGER);
          const { sink, handle } = watch({ status: 'completed' });
          await later(6000);
          await handle.done;
          expect(WORDS.test(sink.body)).to.equal(isShown);
        });
      }

      it('the job ends while its request goes on: its last state is judged by what the request rests on', async () => {
        const { world, watch, read } = jobOf();
        const { sink, handle } = watch();
        world.commit(READ);
        await later(100);
        closed = ['rec-later'];
        read(2, 'rec-later');
        const from = sink.body.length;
        world.commit(Number.MAX_SAFE_INTEGER);
        await later(6000);
        await handle.done;
        expect(sink.body.slice(from)).to.not.match(WORDS);
      });

      it('the job goes on after its request ended: the answer of the request decides', async () => {
        for (const isShown of [true, false]) {
          const { world, watch } = jobOf('completed');
          answerShown = isShown;
          const { sink } = watch();
          world.commit(READ);
          await later(100);
          await speaks(world);
          expect(WORDS.test(sink.body)).to.equal(isShown);
        }
      });

      it("the request's journal can't be read as the job's page is opened: nothing until it is", async () => {
        const { world, watch } = jobOf();
        world.unreadable.add(REQUEST);
        const { sink } = watch();
        world.commit(READ);
        await later(100);
        await speaks(world);
        expect(sink.body).to.include('access_check_unavailable').and.to.not.match(WORDS);
        world.unreadable.clear();
        await later(5000);
        expect(sink.body).to.match(WORDS);
      });

      it("the request's journal can't be read while the job's page is open: no word until it is", async () => {
        const { world, watch, read } = jobOf();
        const { sink } = watch();
        await later(100);
        read(2, 'rec-later');
        closed = ['rec-later'];
        world.unreadable.add(REQUEST);
        world.commit(READ);
        await later(5000);
        await speaks(world);
        await later(20_000);
        expect(sink.body).to.not.match(WORDS);
        world.unreadable.clear();
        await later(35_000);
        expect(sink.body).to.include(JSON.stringify([TAKE_BACK])).and.to.not.match(WORDS);
      });

      it('a source its request reads while a reply is being written, closed: no word after one interval', async () => {
        const { world, watch, read } = jobOf();
        const { sink } = watch();
        world.commit(READ);
        await later(100);
        const [first, ...rest] = world.journal.live.filter((d) => d.frame.kind === 'text_delta');
        world.bus.publish(first!.frame);
        await settle();
        expect(text(sink.frames())).to.not.equal('');
        closed = ['rec-later'];
        read(2, 'rec-later');
        await later(5100);
        const said = text(sink.frames());
        for (const { frame } of rest) world.bus.publish(frame);
        await settle();
        expect(rest).to.not.deep.equal([]);
        expect(text(sink.frames())).to.equal(said);
      });

      for (const isShown of [true, false]) {
        it(`its request ends while the job is open, its answer ${isShown ? 'shown' : 'hidden'}: the words ${isShown ? 'go on' : 'stop'} within one interval`, async () => {
          const { world, watch } = jobOf();
          const { sink, handle } = watch();
          world.commit(READ);
          await later(100);
          answerShown = isShown;
          request = { ...request!, status: 'completed' };
          await later(5100);
          const from = sink.body.length;
          await speaks(world);
          expect(WORDS.test(sink.body.slice(from))).to.equal(isShown);
          world.commit(ANSWERED);
          await later(100);
          expect(WORDS.test(sink.body.slice(from))).to.equal(isShown);
          handle.close();
          expect(clock.countTimers(), 'the sweeper of the bus alone').to.equal(1);
        });
      }

      it('a file sent to its request that a service agent had read, closed since: all shown of the job goes', async () => {
        const { world, watch } = jobOf();
        const base = { ...world.journal.events[0]!, streamId: REQUEST, runId: REQUEST };
        world.visible.push({ ...base, seq: 2, type: CITATIONS, data: { callId: 'c', asAgent: true, knownRecordIds: ['rec-sent'] } });
        const { sink } = watch();
        world.commit(READ);
        await later(100);
        await speaks(world);
        closed = ['rec-sent'];
        await later(5100);
        expect(sink.body).to.match(WORDS).and.to.not.include(JSON.stringify([TAKE_BACK]));
        world.visible.push({ ...base, seq: 3, type: 'input.queued', data: { messageSeq: 3, attachments: [{ recordId: 'rec-sent' }] } });
        await later(10_100);
        expect(sink.body).to.include(JSON.stringify([TAKE_BACK]));
      });

      it('its request ends hidden while no check answers for the job: all shown of it goes within one interval', async () => {
        const { world, watch } = jobOf();
        const { sink } = watch();
        world.commit(READ);
        await later(100);
        await speaks(world);
        expect(sink.body).to.match(WORDS);
        world.openNow.returns(new Promise(() => undefined));
        await later(20_000);
        answerShown = false;
        request = { ...request!, status: 'completed' };
        expect(sink.body).to.not.include(JSON.stringify([TAKE_BACK]));
        await later(5100);
        expect(sink.body.split(JSON.stringify([TAKE_BACK]))).to.have.length(2);
      });

      it('its request ends while neither check answers: nothing is taken back, and the words go on once both do', async () => {
        const { world, watch } = jobOf();
        const { sink } = watch();
        world.commit(READ);
        await later(100);
        world.openNow.callsFake(() => new Promise(() => undefined));
        await later(20_000);
        isUnconfirmed = true;
        request = { ...request!, status: 'completed' };
        await later(10_100);
        await speaks(world);
        expect(sink.body).to.not.match(WORDS).and.to.not.include(JSON.stringify([TAKE_BACK]));
        isUnconfirmed = false;
        world.openNow.callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, recordIds)));
        await later(90_000);
        expect(text(sink.frames())).to.equal('You get 25 days of paid leave a year.');
        expect(sink.body).to.not.include(JSON.stringify([TAKE_BACK]));
      });

      for (const what of ['request', 'answer'] as const) {
        for (const isShown of [true, false]) {
          it(`the job ends while a look at its request waits for the ${what}: the end doesn't wait, and its own verdict (${isShown ? 'shown' : 'hidden'}) stands`, async () => {
            const { world, watch } = jobOf();
            const { sink, handle } = watch();
            world.commit(READ);
            await later(100);
            world.openNow.callsFake(() => new Promise(() => undefined));
            await later(20_000);
            let answers = (): void => undefined;
            slow = { [what]: new Promise<void>((resolve) => (answers = resolve)) };
            // What the look was told is the opposite of what holds at the end.
            answerShown = !isShown;
            request = { ...request!, status: 'completed' };
            await later(5100);
            expect(slow[what], 'the look has begun').to.equal(undefined);
            answerShown = isShown;
            world.openNow.callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, recordIds)));
            world.commit(Number.MAX_SAFE_INTEGER);
            await later(6000);
            expect(sink.ended).to.equal(true);
            await handle.done;
            expect(WORDS.test(sink.body)).to.equal(isShown);
            const said = sink.body;
            answers();
            await later(6000);
            expect(sink.body).to.equal(said);
          });
        }
      }

      for (const how of ['as it streams', 'in its journal'] as const) {
        for (const what of ['request', 'answer'] as const) {
          it(`the job spoke ${how} and ended while its look at a request that ended hidden waits for the ${what}: no word before the end's own verdict, nor after it`, async () => {
            const { world, watch } = jobOf();
            const { sink, handle } = watch();
            world.commit(READ);
            await later(1500);
            world.openNow.callsFake(() => new Promise(() => undefined));
            // At once: the words stand in line before the stream's next look at the request, not behind it.
            if (how === 'as it streams') await speaks(world);
            else world.commit(ANSWERED);
            await later(20_000);
            slow = { [what]: new Promise<void>(() => undefined) };
            answerShown = false;
            request = { ...request!, status: 'completed' };
            await later(5100);
            expect(slow[what]).to.equal(undefined);
            let answers = (): void => undefined;
            slow = { answer: new Promise<void>((resolve) => (answers = resolve)) };
            world.openNow.callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, recordIds)));
            // The checks answer first; the words still wait for the look then.
            await later(40_000);
            expect(sink.body).to.not.match(WORDS);
            world.commit(Number.MAX_SAFE_INTEGER);
            await later(6000);
            expect(slow.answer, 'the end has asked').to.equal(undefined);
            expect(sink.body).to.not.match(WORDS);
            answers();
            await later(6000);
            await handle.done;
            expect(sink.body).to.not.match(WORDS);
          });
        }
      }

      it('its look at a request that ended hidden is slow while checks answer again: no word comes before its verdict', async () => {
        const { world, watch } = jobOf();
        const { sink } = watch();
        world.commit(READ);
        await later(100);
        world.openNow.callsFake(() => new Promise(() => undefined));
        await later(20_000);
        let answers = (): void => undefined;
        slow = { answer: new Promise<void>((resolve) => (answers = resolve)) };
        answerShown = false;
        request = { ...request!, status: 'completed' };
        await later(5100);
        expect(slow.answer).to.equal(undefined);
        await speaks(world);
        world.openNow.callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, recordIds)));
        await later(40_000);
        expect(sink.body).to.not.match(WORDS);
        answers();
        await later(6000);
        expect(sink.body).to.include(JSON.stringify([TAKE_BACK])).and.to.not.match(WORDS);
      });

      for (const [isShown, then] of [[true, 'they go on'], [false, 'all shown of the job goes']] as const) {
        it(`its request has ended and only the chat can't check its answer: the job's words wait; once it can, ${then}`, async () => {
          const { world, watch } = jobOf();
          const { sink } = watch();
          world.commit(READ);
          await later(100);
          isUnconfirmed = true;
          request = { ...request!, status: 'completed' };
          await later(5100);
          world.commit(10);
          await speaks(world);
          await later(10_000);
          expect(sink.body).to.not.match(WORDS).and.to.not.include(JSON.stringify([TAKE_BACK]));
          isUnconfirmed = false;
          answerShown = isShown;
          await later(90_000);
          expect(text(sink.frames())).to.equal(isShown ? 'You get 25 days of paid leave a year.' : '');
          expect(sink.body.includes(JSON.stringify([TAKE_BACK]))).to.equal(!isShown);
        });
      }

      for (const missing of ['neither check answers', "the chat can't check its answer"] as const) {
        it(`its request has ended and ${missing}: a page opened or reconnected then shows nothing until that is over, then all of the job`, async () => {
          const { world, watch } = jobOf();
          const { sink: first } = watch();
          world.commit(READ);
          await later(100);
          const lastEventId = parseSse(first.body).at(-1)!.id!;
          world.commit(10);
          await speaks(world);
          request = { ...request!, status: 'completed' };
          isUnconfirmed = true;
          if (missing === 'neither check answers') world.openNow.callsFake(() => new Promise(() => undefined));
          const opened = [watch(), watch({}, lastEventId)];
          await later(20_000);
          for (const { sink } of opened) expect(sink.body).to.not.match(WORDS);
          isUnconfirmed = false;
          world.openNow.callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, recordIds)));
          await later(90_000);
          for (const { sink } of opened) expect(text(sink.frames())).to.equal('You get 25 days of paid leave a year.');
        });
      }

      it('its request is gone: nothing of the job, whether that was so when it was opened or came later', async () => {
        const { world, watch } = jobOf();
        const before = watch();
        world.commit(READ);
        await later(100);
        request = null;
        const after = watch();
        await later(5100);
        const from = before.sink.body.length;
        await speaks(world);
        expect(before.sink.body.slice(from)).to.not.match(WORDS);
        expect(after.sink.body).to.not.match(WORDS).and.to.not.include('TOOL_CALL').and.to.not.include(JSON.stringify(String(world.run.input?.query)));
      });

      it('its request has ended hidden and the read for that verdict fails once: asked again at the next look', async () => {
        const { world, watch } = jobOf();
        const { sink } = watch();
        world.commit(READ);
        await later(100);
        answerShown = false;
        request = { ...request!, status: 'completed' };
        // The look finds that it ended, and the verdict's own read fails.
        failsIn = 2;
        await later(5100);
        expect(failsIn).to.equal(0);
        const from = sink.body.length;
        await later(5100);
        await speaks(world);
        expect(sink.body.slice(from)).to.not.match(WORDS);
      });

      it('its request can not be read for a while: the open job goes on, and follows it once it can', async () => {
        const { world, watch } = jobOf();
        const { sink } = watch();
        world.commit(READ);
        await later(100);
        const kept = request;
        isDown = true;
        await later(10_100);
        await speaks(world);
        expect(sink.body).to.match(WORDS);
        isDown = false;
        request = { ...kept!, status: 'completed' };
        answerShown = false;
        const from = sink.body.length;
        await later(5100);
        await speaks(world);
        expect(sink.body.slice(from)).to.not.match(WORDS);
      });

      it('nothing closed: the job is written out', async () => {
        const { world, watch } = jobOf();
        const { sink } = watch();
        world.commit(READ);
        await later(100);
        await speaks(world);
        expect(text(sink.frames())).to.equal('You get 25 days of paid leave a year.');
      });
    });

    for (const own of [['rec-own'], []]) {
      it(`a child's journal can't be read (${own.length === 0 ? 'nothing else is known' : 'the rest is open'}): a page opened then shows nothing until it is, one already open goes on`, async () => {
        const world = reading({ knownRecordIds: own });
        const at = world.journal.events.findIndex((e) => e.seq === 10);
        const base = world.journal.events[at]!;
        world.journal.events[at] = { ...base, type: 'child.spawned', writer: 'node', data: { childRunId: 'run-child', invocationId: 't1.0', taskId: 'research', grantDigest: `sha256:${'a'.repeat(64)}` } };
        const first = open(world);
        world.commit(READ);
        await later(100);
        const child = { ...base, streamId: 'run-child', runId: 'run-child', seq: 1, type: CITATIONS, data: { callId: 'c', knownRecordIds: ['rec-child'] } };
        world.unreadable.add('run-child');
        const { sink } = open(world);
        await later(100);
        const reads = world.storeReads;
        await later(20_000);
        expect(world.storeReads - reads, 'read again by the clock alone').to.be.lessThan(12);
        await speaks(world);
        expect(first.sink.body).to.match(WORDS);
        expect(sink.body).to.include('access_check_unavailable').and.to.not.match(WORDS).and.to.not.include('TOOL_CALL');
        world.unreadable.clear();
        world.visible.push(child);
        await later(5000);
        expect(sink.body).to.match(WORDS);
        closed = ['rec-child'];
        const { sink: last } = open(world);
        await later(100);
        expect(last.body).to.not.match(WORDS);
      });
    }

    describe("the journal of a sub-agent can't be read while the page is open", () => {
      /** Followed from its start; `reader` has read `rec-child`, which the run rests on from `READ` on. */
      const spawning = async (own: string[], reader = 'run-child') => {
        const world = reading({ knownRecordIds: own });
        const at = world.journal.events.findIndex((e) => e.seq === 10);
        const base = world.journal.events[at]!;
        world.journal.events[at] = { ...base, type: 'child.spawned', writer: 'node', data: { childRunId: 'run-child', invocationId: 't1.0', taskId: 'research', grantDigest: `sha256:${'a'.repeat(64)}` } };
        if (reader !== 'run-child')
          world.visible.push({ ...world.journal.events[at]!, streamId: 'run-child', runId: 'run-child', seq: 1, data: { ...world.journal.events[at]!.data, childRunId: reader } });
        world.visible.push({ ...base, streamId: reader, runId: reader, seq: 1, type: CITATIONS, data: { callId: 'c', knownRecordIds: ['rec-child'] } });
        world.commit(5);
        const page = open(world);
        await later(100);
        return { world, ...page };
      };

      for (const [own, reader] of [[['rec-own'], 'run-child'], [[], 'run-child'], [['rec-own'], 'run-helper'], [[], 'run-helper']] as const) {
        for (const isClosed of [true, false]) {
          it(`${reader}: no word goes out until it is (${own.length === 0 ? 'nothing else is known' : 'the rest is open'}), then ${isClosed ? 'its source is found closed: none ever' : 'all of them'}`, async () => {
            const { world, sink } = await spawning([...own], reader);
            world.unreadable.add(reader);
            if (isClosed) closed = ['rec-child'];
            world.commit(READ);
            await later(100);
            await speaks(world);
            const reads = world.storeReads;
            await later(60_000);
            expect(sink.body).to.not.match(WORDS);
            expect(world.storeReads - reads, 'read again by the clock alone').to.be.lessThan(12);
            world.unreadable.clear();
            await later(35_000);
            expect(world.openNow.lastCall.args[0].recordIds).to.include('rec-child');
            expect(text(sink.frames())).to.equal(isClosed ? '' : 'You get 25 days of paid leave a year.');
            expect(sink.body.includes(JSON.stringify([TAKE_BACK]))).to.equal(isClosed);
          });
        }
      }

      it('one read that fails holds nothing up: it is read again at once', async () => {
        const { world, sink } = await spawning(['rec-own']);
        let reads = 0;
        sinon.stub(world.unreadable, 'has').callsFake((runId) => runId === 'run-child' && (reads += 1) === 1);
        world.commit(READ);
        await later(100);
        expect(reads).to.be.greaterThan(1);
        await speaks(world);
        expect(text(sink.frames())).to.equal('You get 25 days of paid leave a year.');
      });

      for (const own of [[], ['rec-own']]) {
        for (const down of ['once', '5 s'] as const) {
          it(`${down}, and its tool named no source (${own.length === 0 ? 'nothing else is known' : 'the rest is open'}): the words come once it can be`, async () => {
            const { world, sink } = await spawning(own);
            const at = world.visible.findIndex((e) => e.runId === 'run-child');
            const outcome = world.journal.events.find((e) => e.type === 'tool.outcome')!;
            world.visible[at] = { ...outcome, streamId: 'run-child', runId: 'run-child', seq: 1 };
            let reads = 0;
            if (down === 'once') sinon.stub(world.unreadable, 'has').callsFake((runId) => runId === 'run-child' && (reads += 1) === 1);
            else world.unreadable.add('run-child');
            world.commit(READ);
            await later(down === 'once' ? 100 : 5000);
            world.unreadable.clear();
            await speaks(world);
            await later(20_000);
            expect(text(sink.frames())).to.equal('You get 25 days of paid leave a year.');
          });
        }
      }

      it('the end of the run does not wait for it: the saved answer comes as the chat shows it', async () => {
        const { world, sink, handle } = await spawning(['rec-own']);
        world.unreadable.add('run-child');
        world.commit(READ);
        await later(100);
        await speaks(world);
        world.commit(Number.MAX_SAFE_INTEGER);
        await later(100);
        await handle.done;
        expect(sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
      });
    });

    for (const isClosed of [false, true]) {
      it(`work handed to a sub-agent right after a result waits for its own check: ${isClosed ? 'closed since, it is not told' : 'open, it is'}`, async () => {
        const world = reading();
        const at = world.journal.events.findIndex((e) => e.seq === READ + 1);
        world.journal.events[at] = { ...world.journal.events[at]!, type: 'child.spawned', writer: 'node', data: { childRunId: 'run-child', invocationId: 't1.0', taskId: 'MARK-task', grantDigest: `sha256:${'a'.repeat(64)}` } };
        const { sink } = open(world);
        world.commit(READ);
        await later(1200);
        if (isClosed) closed = ['rec-read'];
        const asked = world.openNow.callCount;
        world.commit(READ + 1);
        await later(100);
        expect(world.openNow.callCount - asked).to.equal(1);
        expect(sink.body.includes('run-child')).to.equal(!isClosed);
      });
    }

    for (const isClosed of [false, true]) {
      it(`a dashboard suggested right after a result waits for its own check: ${isClosed ? 'closed since, it is not told' : 'open, it is'}`, async () => {
        const world = reading();
        const at = world.journal.events.findIndex((e) => e.seq === READ + 1);
        world.journal.events[at] = { ...world.journal.events[at]!, type: 'x.pipeshub.dashboard.proposed', data: SUGGESTED };
        const { sink } = open(world);
        world.commit(READ);
        await later(1200);
        if (isClosed) closed = ['rec-read'];
        const asked = world.openNow.callCount;
        world.commit(READ + 1);
        await later(100);
        expect(world.openNow.callCount - asked).to.equal(1);
        expect(sink.body.includes('MARK-title')).to.equal(!isClosed);
      });
    }

    for (const [type, data] of [
      ['task.updated', { taskId: 't-1', status: 'in_progress' }],
      ['x.pipeshub.dashboard.proposed', SUGGESTED],
      ['x.pipeshub.engine.progress', { tool: 'code_task', taskId: 't-1', kind: 'command', text: 'ls', data: { callId: 'c-1' } }],
    ] as const) {
      it(`${type} between a result and the words does not use up their check`, async () => {
        const world = reading();
        const at = world.journal.events.findIndex((e) => e.seq === READ + 1);
        world.journal.events[at] = { ...world.journal.events[at]!, type, data };
        const { sink } = open(world);
        world.commit(READ);
        await later(1200);
        world.commit(READ + 1);
        await later(1200);
        closed = ['rec-read'];
        await speaks(world);
        expect(sink.body).to.not.match(WORDS);
      });
    }

    for (const recordIds of [['rec-old'], []]) {
      it(`the list it was given is incomplete (${recordIds.length} named): a page opened on it shows no word, however long`, async () => {
        const world = reading();
        const run = { ...world.run, sourcesGiven: { recordIds, complete: false } } as HarnessRun;
        const { sink } = open(world, { run });
        world.commit(READ);
        await later(60_000);
        await speaks(world);
        expect(sink.body).to.include('access_check_unavailable').and.to.not.match(WORDS).and.to.not.include('TOOL_CALL');
      });
    }

    it('a run that rests on nothing asks nothing, and another run of the chat goes on', async () => {
      const lost = reading();
      const other = new World('agent_quick_tool_call');
      closed = ['rec-read'];
      open(lost);
      const { sink } = open(other);
      lost.commit(READ);
      other.commit(READ);
      await later(20_000);
      await speaks(other);
      expect(other.openNow.callCount).to.equal(0);
      expect(sink.body).to.match(WORDS);
    });

    it('no approval card comes from a silenced run; when its wait is over, the stream ends with it', async () => {
      const world = reading();
      const { sink, handle } = open(world);
      world.commit(READ);
      closed = ['rec-read'];
      await later(5000);
      const at = world.journal.events.findIndex((e) => e.seq === 19);
      const base = world.journal.events[at]!;
      const ask = { ...base, type: 'interaction.requested', data: { interactionId: 'ix.approve.t1.0', kind: 'approval' } };
      const stopped = { ...base, seq: 20, type: 'run.cancelled', writer: 'node' as const, data: { reason: 'user' } };
      world.journal.events.splice(at, world.journal.events.length, ask, stopped);
      world.commit(19);
      await later(60_000);
      expect(sink.body).to.not.include('approval_requested');
      expect(sink.ended).to.equal(false);
      world.commit(20);
      await later(6000);
      await handle.done;
      expect(sink.ended).to.equal(true);
    });

    describe('read on another surface: the chat bot and an MCP client', () => {
      const discarded = (sink: Pick<Sink, 'frames'>) => sink.frames().filter((f) => f.type === 'CUSTOM' && f['name'] === 'message_discarded');

      /** The answer as it is written: its words live, which the bot alone is sent, then the whole reply, which both are. */
      const writes = async (world: World) => {
        await speaks(world);
        world.commit(26);
        await settle();
      };

      it('slack: closed after its first words: none follows, and the bot is told to drop those it posted', async () => {
        const world = reading();
        const { sink } = open(world, { audience: 'slack' });
        world.commit(READ);
        await settle();
        const [first, second] = world.journal.live.filter((d) => d.frame.kind === 'text_delta');
        world.bus.publish(first!.frame);
        await settle();
        const said = text(sink.frames());
        expect(said).to.not.equal('');
        expect('You get 25 days of paid leave a year.'.startsWith(said)).to.equal(true);
        const from = sink.frames().length;
        closed = ['rec-read'];
        await later(5000);
        world.bus.publish(second!.frame);
        world.commit(26);
        await later(6000);
        expect(sink.frames().slice(from).map((f) => [f.type, f['name'], f['value']])).to.deep.equal([['CUSTOM', 'message_discarded', { reason: 'no_longer_accessible' }]]);
      });

      for (const audience of ['slack', 'external'] as const) {
        it(`${audience}: closed while its tools still work: no word of it goes out, and its asker is the one asked for`, async () => {
          const world = reading();
          const { sink, handle } = open(world, { audience });
          world.commit(READ);
          await later(600);
          closed = ['rec-read'];
          await later(9400);
          await writes(world);
          await later(6000);
          world.hidden.resolves(true);
          world.commit(Number.MAX_SAFE_INTEGER);
          await later(6000);
          await handle.done;
          expect(world.openNow.firstCall.args[0]).to.deep.equal({ orgId: 'org-1', userId: 'user-1', recordIds: ['rec-read'] });
          const frames = sink.frames();
          expect(frames.at(-1)!.type).to.equal('RUN_FINISHED');
          // The last frame is the saved answer, as the chat judges it.
          expect(JSON.stringify(frames.slice(0, -1))).to.not.match(WORDS);
          expect(sink.body).to.not.include('/answerHidden');
        });

        it(`${audience}: nothing closed: all of it, later by no more than the time of one check`, async () => {
          const CHECK = 300;
          const seen: Array<{ frames: AguiFrame[]; at: number }> = [];
          for (const isChecked of [false, true]) {
            const world = reading();
            if (isChecked)
              world.openNow.callsFake(async ({ recordIds }) => {
                await new Promise((resolve) => setTimeout(resolve, CHECK));
                return saidOf(recordIds, recordIds);
              });
            else world.openNow.callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, recordIds)));
            const { sink, handle } = open(world, { audience });
            const start = Date.now();
            let at = -1;
            world.commit(READ);
            await writes(world);
            for (let waited = 0; waited < 2000; waited += 50) {
              if (at < 0 && WORDS.test(sink.body)) at = Date.now() - start;
              await later(50);
            }
            world.commit(Number.MAX_SAFE_INTEGER);
            await later(6000);
            await handle.done;
            seen.push({ frames: sink.frames(), at });
          }
          const [free, checked] = seen;
          expect(normalizeFrames(checked!.frames)).to.deep.equal(normalizeFrames(free!.frames));
          expect(free!.at).to.equal(0);
          expect(checked!.at).to.be.greaterThan(0).and.at.most(CHECK + 50);
          expect(discarded({ frames: () => checked!.frames })).to.deep.equal([]);
          if (audience === 'slack') expect(text(checked!.frames)).to.equal('You get 25 days of paid leave a year.');
          expect(JSON.stringify(checked!.frames.at(-1))).to.include('The answer [1] [2].');
        });

        it(`${audience}: no check answers: the words wait without a word about it, and all follow once one does`, async () => {
          const world = reading();
          const { sink } = open(world, { audience });
          world.commit(READ);
          await later(3000);
          world.openNow.rejects(new Error('down'));
          await writes(world);
          await later(12_000);
          expect(sink.body).to.not.match(WORDS).and.to.not.include('/answerHidden');
          world.openNow.callsFake(({ recordIds }) => Promise.resolve(saidOf(recordIds, recordIds)));
          await later(31_000);
          expect(discarded(sink)).to.deep.equal([]);
          if (audience === 'slack') expect(text(sink.frames())).to.equal('You get 25 days of paid leave a year.');
          else expect(sink.body).to.match(WORDS);
        });
      }

      for (const audience of ['owner', 'slack', 'external'] as const) {
        for (const order of ['after its search ended', 'while its search ran'] as const) {
          it(`${audience}: a file closed ${order}, which found it all the same: no word of the answer written from it goes out`, async () => {
            const world = reading();
            const { sink, handle } = open(world, { audience });
            const started = world.journal.events.find((e) => e.type === 'tool.intent')!.seq;
            world.commit(started);
            await later(500);
            if (order === 'while its search ran') closed = ['rec-read'];
            await later(500);
            world.commit(READ);
            await later(500);
            closed = ['rec-read'];
            await later(1000);
            world.commit(ANSWERED - 1);
            await later(10_000);
            await writes(world);
            await later(6000);
            world.hidden.resolves(true);
            world.commit(Number.MAX_SAFE_INTEGER);
            await later(6000);
            await handle.done;
            const frames = sink.frames();
            expect(frames.at(-1)!.type).to.equal('RUN_FINISHED');
            expect(JSON.stringify(frames.slice(0, -1))).to.not.match(WORDS);
          });
        }
      }

      it("someone else's view of the run is not asked about here: it has its own check at the end", async () => {
        const world = reading();
        const { sink, handle } = open(world, { audience: 'shared', viewerId: 'user-2' });
        world.commit(READ);
        await later(6000);
        await speaks(world);
        world.commit(Number.MAX_SAFE_INTEGER);
        await later(6000);
        await handle.done;
        expect(world.openNow.callCount).to.equal(0);
        expect(sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
      });
    });
  });

  describe('C-6: one citation check per shared subscription, with the viewer\'s credential', () => {
    const cited = [recordCitation('rec-open', 1), recordCitation('rec-closed', 2), webCitation(3)];
    const shared = (world: World, extra: Record<string, unknown> = {}) => ({
      run: world.run,
      audience: 'shared' as const,
      viewerId: 'user-2',
      authorization: 'Bearer viewer',
      requestId: 'req-share',
      ...extra,
    });

    it('a live shared stream checks once, before its end, and hides what the viewer cannot read', async () => {
      const world = new World('agent_quick_tool_call', 3, true, cited);
      world.records.grant('Bearer viewer', 'rec-open');
      const sink = new Sink();
      const handle = world.service.open(shared(world), sink);
      await world.runWorker();
      await handle.done;
      expect(world.records.queries).to.deep.equal([{ authorization: 'Bearer viewer', sources: [indexed('rec-open'), indexed('rec-closed')] }]);
      expect(sink.body).to.include('NAME-rec-open');
      expect(sink.body).to.include('example.test/page');
      for (const leak of leaksOf('rec-closed')) expect(sink.body, leak).to.not.include(leak);
      expect(sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
      expect(world.conversationReads, 'the conversation read for the check is the one RUN_FINISHED carries').to.equal(1);
      const lines = world.logged('citations.access_checked');
      expect(lines).to.have.length(1);
      expect(lines[0]![0]).to.equal('info');
      expect(lines[0]![2]).to.include({
        allowed: 1,
        denied: 1,
        orgId: 'org-1',
        sessionId: world.run.sessionId,
        runId: world.run.runId,
        requestId: 'req-share',
        surface: 'stream',
      });
      expect(JSON.stringify(world.log.lines), 'no denied record id in any log line').to.not.include('rec-closed');
    });

    it('C-18: a live citation is shown through its readable indexed copy; without one it is hidden as unverifiable', async () => {
      const world = new World('agent_quick_tool_call', 3, true, [liveCitation('f-copy', 1), liveCitation('f-none', 2), webCitation(3)]);
      world.records.grant('Bearer viewer', 'copy-1').indexCopy('DRIVE', 'f-copy', 'copy-1');
      world.commit(Number.MAX_SAFE_INTEGER);
      const sink = new Sink();
      await world.service.open(shared(world), sink).done;
      expect(world.records.queries).to.deep.equal([{ authorization: 'Bearer viewer', sources: [live('f-copy'), live('f-none')] }]);
      expect(sink.body).to.include('NAME-f-copy');
      for (const leak of [...leaksOf('f-none'), 'TEMP-f-none']) expect(sink.body, leak).to.not.include(leak);
      const [, , meta] = world.logged('citations.access_checked')[0]!;
      expect(meta).to.include({ allowed: 1, denied: 0, unverifiable: 1, records: 2 });
      expect(meta).to.include({ liveAllowed: 1, liveDenied: 0, liveUnverifiable: 1 });
      expect(meta).to.not.have.property('indexedAllowed');
      expect(JSON.stringify(world.log.lines)).to.not.include('f-none');
    });

    it('the check covers what the finished conversation cites beyond the journal', async () => {
      const world = new World('agent_quick_tool_call', 3, true, [recordCitation('rec-open', 1)], [
        recordCitation('rec-open', 1),
        liveCitation('f-copy', 2),
      ]);
      world.records.grant('Bearer viewer', 'rec-open', 'copy-1').indexCopy('DRIVE', 'f-copy', 'copy-1');
      world.commit(Number.MAX_SAFE_INTEGER);
      const sink = new Sink();
      await world.service.open(shared(world), sink).done;
      expect(world.records.queries).to.deep.equal([{ authorization: 'Bearer viewer', sources: [indexed('rec-open'), live('f-copy')] }]);
      expect(sink.body).to.include('NAME-f-copy');
    });

    it('a reconnect is a new subscription: it checks again and sees access revoked since', async () => {
      const world = new World('agent_quick_tool_call', 3, true, cited);
      world.records.grant('Bearer viewer', 'rec-open', 'rec-closed');
      world.commit(Number.MAX_SAFE_INTEGER);
      const first = new Sink();
      await world.service.open(shared(world), first).done;
      expect(first.body).to.include('NAME-rec-closed');
      const cut = parseSse(first.body)[2]!.id!;
      world.records.revoke('Bearer viewer', 'rec-closed');
      const second = new Sink();
      await world.service.open(shared(world, { lastEventId: cut }), second).done;
      expect(world.records.queries).to.have.length(2);
      for (const leak of leaksOf('rec-closed')) expect(second.body, leak).to.not.include(leak);
      expect(second.body).to.include('NAME-rec-open');
    });

    it('fails closed: when the check fails every record citation is hidden, the failure logged, and the stream still ends', async () => {
      const world = new World('agent_quick_tool_call', 3, true, cited);
      world.records.grant('Bearer viewer', 'rec-open', 'rec-closed');
      world.records.failWith = 'unavailable';
      world.commit(Number.MAX_SAFE_INTEGER);
      const sink = new Sink();
      await world.service.open(shared(world), sink).done;
      for (const leak of [...leaksOf('rec-open'), ...leaksOf('rec-closed')]) expect(sink.body, leak).to.not.include(leak);
      expect(sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
      const [level, , meta] = world.logged('citations.access_check_failed')[0]!;
      expect(level).to.equal('warn');
      expect(meta).to.include({ reason: 'unavailable', runId: world.run.runId, requestId: 'req-share', choice: 'hide_record_citations' });
    });

    it('a shared stream without the viewer\'s credential asks nothing and hides record citations', async () => {
      const world = new World('agent_quick_tool_call', 3, true, cited);
      world.commit(Number.MAX_SAFE_INTEGER);
      const sink = new Sink();
      await world.service.open(shared(world, { authorization: undefined }), sink).done;
      expect(world.records.queries).to.deep.equal([]);
      expect(sink.body).to.not.include('NAME-rec-open');
      expect(world.logged('citations.access_check_failed')[0]![2]).to.include({ reason: 'no_credential' });
    });

    it('the owner\'s stream makes no check and keeps every citation', async () => {
      const world = new World('agent_quick_tool_call', 3, true, cited);
      const sink = new Sink();
      const handle = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query, authorization: 'Bearer owner' }, sink);
      await world.runWorker();
      await handle.done;
      expect(world.records.queries).to.deep.equal([]);
      for (const leak of leaksOf('rec-closed')) expect(sink.body).to.include(leak);
      expect(world.logged('citations.access_checked')).to.deep.equal([]);
    });
  });

  describe('a run watched by someone else shows its answer only when every record behind it is theirs to read', () => {
    const NOTICE = "This answer uses sources you don't have access to.";
    const TOOL = 'TOOL-OUTPUT';
    const FILE = '33333333-3333-4333-8333-333333333333';
    const appConfig = { aiBackend: 'http://localhost:8000', jwtSecret: 'x'.repeat(32), scopedJwtSecret: 'y'.repeat(32) } as never;
    const OTHER = 'Other answer about the board';
    const conversation = (world: World, over: { question?: object; answer?: object; before?: object[] } = {}): Record<string, unknown> => ({
      _id: world.run.sessionId,
      initiator: 'user-1',
      sharedWith: [{ userId: 'user-2' }, { userId: 'user-3' }],
      compactedSummary: 'SUMMARY-of-everything',
      messages: [
        ...(over.before ?? []),
        { messageType: 'user_query', content: 'q', ...over.question },
        {
          messageType: 'bot_response',
          runId: world.run.runId,
          content: 'STORED answer',
          reasoning: [{ content: TOOL }],
          tools: [{ toolName: 'knowledgegraph__search', toolResult: TOOL }],
          parts: [
            { type: 'text', content: `narration ${TOOL}` },
            {
              type: 'tool_call',
              toolCallId: 'call-search',
              toolName: 'knowledgegraph__search',
              args: '{"query":"paid leave"}',
              status: 'completed',
              resultPreview: TOOL,
            },
            { type: 'text', content: 'STORED answer', isFinal: true },
          ],
          notFound: { subject: 's', hits: 0, line: 'l', near: [TOOL] },
          sourcesRead: { recordIds: [], complete: true, callsCounted: true },
          sourcesGiven: { recordIds: [], complete: true },
          ...over.answer,
        },
      ],
    });
    const readable = (ids: string[] | null): void => {
      sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(() =>
        ids === null
          ? Promise.reject(new Error('down'))
          : Promise.resolve({ statusCode: 200, data: { accessible: ids, accessibleUrls: [], unmatchedUrls: [] }, msg: '' } as never),
      );
    };
    const watch = async (
      world: World,
      stored: Record<string, unknown>,
      request: Partial<Parameters<RunStreamService['open']>[0]> = {},
    ): Promise<Sink> => {
      world.stored = stored;
      world.view = (viewer, read, opts) => redactRunConversationFor(appConfig, viewer, read, opts);
      const sink = new Sink();
      const handle = world.service.open(
        { run: world.run, audience: 'shared', viewerId: 'user-2', authorization: 'Bearer viewer', ...request },
        sink,
      );
      await world.runWorker();
      await handle.done;
      return sink;
    };
    const answerOf = async (world: World): Promise<string> => {
      const sink = new Sink();
      await world.service.open({ run: world.run, audience: 'owner' }, sink).done;
      const snapshot = sink.frames().filter((f) => f.type === 'STATE_SNAPSHOT').map((f) => f['snapshot'] as Record<string, unknown>);
      return String(snapshot.find((s) => s['final'] === true)!['answer']);
    };
    // These rows are the whole chat: its store holds nothing before them.
    beforeEach(() => {
      configureVisibility({ rowsUpTo: async () => [] });
      configureHeldSources(undefined, async () => false);
    });
    afterEach(() => {
      sinon.restore();
      configureHeldSources(undefined);
      resetVisibility();
    });

    it('an answer whose run a memory reached is not sent to the viewer, though every source is theirs to read', async () => {
      const world = new World('agent_quick_tool_call');
      readable([FILE]);
      configureHeldSources(undefined, async () => true);
      const sink = await watch(world, conversation(world, { answer: { sourcesGiven: undefined } }));
      expect(sink.body).to.include(NOTICE).and.not.include('You get 25 days of paid leave a year.');
    });

    it('withheld: no answer text, citation, step or earlier answer reaches the viewer', async () => {
      const world = new World('agent_quick_tool_call');
      readable([]);
      const stored = conversation(world, {
        question: { attachments: [{ recordId: FILE, recordName: 'secret.pdf' }] },
        before: [
          { messageType: 'user_query', content: 'before' },
          { messageType: 'bot_response', content: OTHER, citations: [{ citationId: 'c', citationData: { content: OTHER, metadata: { recordId: FILE } } }] },
        ],
      });
      const sink = await watch(world, stored);
      const answer = await answerOf(world);

      expect(answer.length).to.be.greaterThan(0);
      for (const leaked of [JSON.stringify(answer).slice(1, -1), 'STORED answer', TOOL, OTHER, 'secret.pdf', FILE, 'SUMMARY-of-everything', 'user-3'])
        expect(sink.body, leaked).to.not.include(leaked);
      expect(sink.body).to.include(NOTICE);
      const deltas = sink.frames().filter((f) => f.type === 'STATE_DELTA').flatMap((f) => f['delta'] as Array<{ path: string; value: unknown }>);
      expect([...new Set(deltas.filter((op) => op.path === '/normalizedAnswer').map((op) => op.value))]).to.deep.equal([NOTICE]);
      expect(sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
    });

    it('before the run ends, and its access is decided, no answer text is sent', async () => {
      const world = new World('agent_quick_tool_call');
      readable([]);
      world.stored = conversation(world);
      world.view = (viewer, read, opts) => redactRunConversationFor(appConfig, viewer, read, opts);
      const sink = new Sink();
      const handle = world.service.open({ run: world.run, audience: 'shared', viewerId: 'user-2', authorization: 'Bearer viewer' }, sink);
      const end = world.journal.events.filter((e) => e.runId === world.run.runId && e.type.startsWith('run.')).at(-1)!.seq;
      world.commit(end - 1);
      await settle();
      expect(sink.body).to.not.include('/normalizedAnswer');
      world.commit(Number.MAX_SAFE_INTEGER);
      await handle.done;
      expect(sink.body).to.include(JSON.stringify(await answerOf(world)).slice(1, -1));
    });

    it("the frame it ends with names nobody else as a row's writer, and names the viewer", async () => {
      const world = new World('agent_quick_tool_call');
      readable([]);
      const sink = await watch(world, conversation(world, {
        question: { authorUserId: 'someone-else' },
        answer: { requestedBy: 'someone-else' },
        before: [{ messageType: 'user_query', content: 'asked by the viewer', authorUserId: 'user-2' }],
      }));
      expect(sink.body).to.include('asked by the viewer');
      expect(sink.body).to.include('"authorUserId":"user-2"');
      expect(sink.body).to.not.include('someone-else');
    });

    // The turn is a copied one, in a chat that is `user-1`'s now; `noted`: whom its rows note as who said it.
    for (const [asker, noted, known] of [
      ['user-9', 'user-9', true],
      ['user-9', 'user-9', false],
      ['user-9', null, true],
      ['user-9', null, false],
      ['user-9', undefined, false],
      ['user-1', 'user-1', true],
    ] as const)
      it(`a copied answer ${asker} asked for, noted as ${String(noted)}'s, that cites a record ${known ? 'known' : 'not known'} to be open`, async () => {
        const world = new World('agent_quick_tool_call');
        const record = known ? 'rec-open' : 'rec-closed';
        world.records.grant('Bearer owner', 'rec-open');
        readable(known ? [record] : []);
        const by = { copied: true, ...(noted !== undefined && { metadata: { partAuthorId: noted } }) };
        const copied = {
          ...conversation(world),
          messages: [
            { messageType: 'user_query', content: 'q', authorUserId: asker, ...by },
            {
              messageType: 'bot_response',
              content: 'COPIED answer',
              requestedBy: asker,
              parts: [{ type: 'text', content: 'COPIED answer', isFinal: true }],
              citations: [{ citationId: 'c', citationData: recordCitation(record, 1) }],
              sourcesRead: { recordIds: [], complete: true, callsCounted: true, memories: false },
              sourcesGiven: { recordIds: [], complete: true },
              ...by,
            },
          ],
        };
        const sink = await watch(world, copied, { audience: 'owner', viewerId: undefined, authorization: 'Bearer owner' });
        expect(sink.body.includes('COPIED answer')).to.equal(known);
        expect(sink.body.includes(`NAME-${record}`)).to.equal(known);
      });

    it('a failed access check withholds it, whatever it cites', async () => {
      const world = new World('agent_quick_tool_call');
      readable(null);
      const sink = await watch(world, conversation(world, { question: { attachments: [{ recordId: FILE }] } }));
      expect(sink.body).to.include(NOTICE);
      expect(sink.body).to.not.include('STORED answer');
    });

    it('a citation check that cannot be made withholds it even when it cites nothing', async () => {
      const world = new World('agent_quick_tool_call');
      readable([]);
      world.records.failWith = 'unavailable';
      const sink = await watch(world, conversation(world, {
        before: [
          { messageType: 'user_query', content: 'before' },
          { messageType: 'bot_response', content: OTHER, citations: [{ citationId: 'c', citationData: recordCitation('rec-open', 1) }] },
        ],
      }));
      expect(sink.body).to.include(NOTICE);
      for (const leaked of ['STORED answer', OTHER, 'NAME-rec-open']) expect(sink.body, leaked).to.not.include(leaked);
    });

    it('every source readable: the answer is shown, without reasoning, tool steps or narration', async () => {
      const world = new World('agent_quick_tool_call');
      readable([FILE]);
      const sink = await watch(world, conversation(world, { question: { attachments: [{ recordId: FILE }] } }));
      expect(sink.body).to.include(JSON.stringify(await answerOf(world)).slice(1, -1));
      expect(sink.body).to.include('STORED answer');
      expect(sink.body).to.not.include(NOTICE);
      expect(sink.body).to.not.include(TOOL);
    });

    // The same row with a step that doesn't say which tool it was: nothing tells what it read, so it stays with its asker.
    it('a step that names no tool keeps the answer from other readers, during the run and after', async () => {
      const world = new World('agent_quick_tool_call');
      readable([FILE]);
      const sink = await watch(world, conversation(world, {
        question: { attachments: [{ recordId: FILE }] },
        answer: { parts: [{ type: 'tool_call', resultPreview: TOOL }, { type: 'text', content: 'STORED answer', isFinal: true }] },
      }));
      expect(sink.body).to.include(NOTICE);
      for (const leaked of [JSON.stringify(await answerOf(world)).slice(1, -1), 'STORED answer', TOOL]) expect(sink.body, leaked).to.not.include(leaked);
    });

    it('what a reader gets of a durable answer they may see: its final text, never a step, and that steps were left out', async () => {
      const world = new World('agent_quick_tool_call');
      readable([FILE]);
      const sink = await watch(world, conversation(world, { question: { attachments: [{ recordId: FILE }] } }));
      const final = sink.frames().filter((f) => f.type === 'STATE_SNAPSHOT').map((f) => f['snapshot'] as Record<string, unknown>).find((snap) => snap['final'] === true)!;
      // The owner's final snapshot of the same run has its tool call and narration; the reader's keeps the final text.
      const owners = (await answerOf(world));
      expect(final['answer']).to.equal(owners);
      expect((final['parts'] as Array<Record<string, unknown>>).every((part) => part['type'] === 'text' && part['isFinal'] === true)).to.equal(true);
      expect(final).to.not.have.property('reasoning');
      expect(final['activityWithheld']).to.equal(true);
      // The saved row in RUN_FINISHED: the same, as a chat read gives it.
      const finished = sink.frames().at(-1)!;
      const rows = ((finished['result'] as Record<string, unknown>)['conversation'] as { messages: Array<Record<string, unknown>> }).messages;
      const answer = rows.find((row) => row['messageType'] === 'bot_response')!;
      expect(answer['activityWithheld']).to.equal(true);
      expect(answer).to.not.have.property('reasoning');
      expect(answer['tools'] ?? []).to.deep.equal([]);
      expect((answer['parts'] as Array<Record<string, unknown>>).map((part) => part['type'])).to.deep.equal(['text']);
      expect(JSON.stringify(finished)).to.not.include(TOOL);
    });

    it("the run's answer after one withheld from the viewer is withheld too, though it cites nothing", async () => {
      const world = new World('agent_quick_tool_call');
      readable([]);
      // The earlier answer cites a record the viewer can't open; the run's own turn reused it and cites nothing.
      const sink = await watch(world, conversation(world, {
        before: [
          { _id: 'row-q1', seq: 1, messageType: 'user_query', content: 'before' },
          { _id: 'row-a1', seq: 2, messageType: 'bot_response', content: OTHER, citations: [{ citationId: 'c', citationData: { content: OTHER, metadata: { recordId: FILE } } }] },
        ],
        question: { _id: 'row-q2', seq: 3 },
        answer: { _id: 'row-a2', seq: 4 },
      }));
      for (const leaked of [OTHER, 'STORED answer', JSON.stringify(await answerOf(world)).slice(1, -1), FILE])
        expect(sink.body, leaked).to.not.include(leaked);
      expect(sink.body).to.include(NOTICE);
      const finished = sink.frames().at(-1)!;
      expect(finished.type).to.equal('RUN_FINISHED');
      const rows = ((finished['result'] as Record<string, unknown>)['conversation'] as { messages: Array<Record<string, unknown>> }).messages;
      // Both answers are hidden from the viewer: the earlier one for its record, the run's own as built on it.
      expect(rows.filter((row) => row['messageType'] === 'bot_response').map((row) => row['answerHidden'] !== undefined)).to.deep.equal([true, true]);
    });

    describe("another person's failed run", () => {
      const REASON = "The AI model's provider isn't responding right now. Please try again in a minute.";
      /** A run whose answer the worker classified as a failure: it ends as answered runs do, and is stored as an error row. */
      const failedWorld = (): World => {
        const world = new World('agent_quick_final_answer');
        const finalized = world.journal.events.find((e) => e.type === 'x.pipeshub.answer.finalized')!;
        finalized.data = { ...finalized.data, answer: REASON, partTexts: [REASON], errorCode: 'provider_unavailable', answerMatchType: 'Error' };
        return world;
      };
      const failedRow = (world: World) =>
        conversation(world, { answer: { messageType: 'error', content: REASON, parts: [{ type: 'text', content: REASON }], errorCode: 'provider_unavailable', tools: [], reasoning: [] } });
      const finalOf = (sink: Sink): Record<string, unknown> =>
        sink.frames().filter((f) => f.type === 'STATE_SNAPSHOT').map((f) => f['snapshot'] as Record<string, unknown>).find((snap) => snap['final'] === true)!;

      it('reads to a viewer as failed, never why: in the final snapshot and in RUN_FINISHED', async () => {
        const world = failedWorld();
        readable([]);
        const sink = await watch(world, failedRow(world));
        for (const leaked of [REASON, 'provider_unavailable']) expect(sink.body, leaked).to.not.include(leaked);
        const final = finalOf(sink);
        expect(final).to.deep.include({ answer: FAILED_FOR_OTHERS, citations: [], reasonWithheld: true });
        expect(final['parts']).to.deep.equal([{ type: 'text', content: FAILED_FOR_OTHERS, isFinal: true }]);
        const finished = sink.frames().at(-1)!;
        expect(finished.type).to.equal('RUN_FINISHED');
        const rows = ((finished['result'] as Record<string, unknown>)['conversation'] as { messages: Array<Record<string, unknown>> }).messages;
        expect(rows.find((row) => row['messageType'] === 'error')).to.deep.include({ content: FAILED_FOR_OTHERS, reasonWithheld: true });
      });

      it('a run that fails outright reads to a viewer as failed, its message, code and servers left out', async () => {
        const world = new World('chat_llm_unavailable');
        readable([]);
        const sink = await watch(world, conversation(world, { answer: { messageType: 'error', content: 'No AI model is set up' } }));
        const error = sink.frames().find((f) => f.type === 'RUN_ERROR')!;
        expect(error).to.deep.equal({ type: 'RUN_ERROR', message: FAILED_FOR_OTHERS, reasonWithheld: true });
        expect(sink.body).to.not.include('No AI model');
      });

      it('its asker keeps the reason', async () => {
        const world = failedWorld();
        readable([]);
        const sink = await watch(world, failedRow(world), { audience: 'owner' });
        expect(finalOf(sink)['answer']).to.equal(REASON);
        expect(sink.body).to.not.include(FAILED_FOR_OTHERS);
        const outright = new World('chat_llm_unavailable');
        const own = await watch(outright, conversation(outright, { answer: { messageType: 'error', content: 'x' } }), { audience: 'owner' });
        expect(own.frames().find((f) => f.type === 'RUN_ERROR')).to.deep.include({ code: 'llm_initialization_failed' });
      });
    });

    it('a viewer nobody named, or a run whose stored answer is gone, reads no answer', async () => {
      for (const [request, rows] of [[{ viewerId: undefined }, undefined], [{}, []]] as const) {
        const world = new World('agent_quick_tool_call');
        const stored = conversation(world);
        const sink = await watch(world, rows === undefined ? stored : { ...stored, messages: [...rows] }, request);
        expect(sink.body).to.include(NOTICE);
        expect(sink.body).to.not.include('STORED answer');
        sinon.restore();
      }
    });

    it("a collaborator's own run ends with their answer whole and the owner's turns as a viewer reads them", async () => {
      const world = new World('agent_quick_tool_call');
      readable([]);
      world.run.actorId = 'user-2';
      const stored = conversation(world, {
        question: { senderId: 'user-2' },
        answer: { senderId: 'user-2', content: 'MY answer', tools: [{ toolName: 'read', toolResult: 'MY-STEP' }] },
        before: [
          { messageType: 'user_query', content: 'before' },
          { messageType: 'bot_response', content: OTHER, tools: [{ toolResult: TOOL }], citations: [{ citationId: 'c', citationData: { content: OTHER, metadata: { recordId: FILE } } }] },
        ],
      });
      const sink = await watch(world, stored, { audience: 'owner' });
      const last = JSON.stringify(sink.frames().at(-1));
      expect(last).to.include('MY answer').and.to.include('MY-STEP');
      for (const leaked of [OTHER, FILE, 'SUMMARY-of-everything', 'user-3']) expect(last, leaked).to.not.include(leaked);
    });

    it('the owner whose own turns are all there is keeps their run whole; their earlier answers are checked as a fetch does', async () => {
      const world = new World('agent_quick_tool_call');
      readable([]);
      const sink = await watch(world, conversation(world, {
        before: [
          { messageType: 'user_query', content: 'before' },
          { messageType: 'bot_response', content: OTHER, citations: [{ citationId: 'c', citationData: { content: OTHER, metadata: { recordId: FILE } } }] },
        ],
      }), { audience: 'owner' });
      const last = JSON.stringify(sink.frames().at(-1));
      for (const kept of ['STORED answer', TOOL, 'SUMMARY-of-everything']) expect(last).to.include(kept);
      expect(last).to.not.include(OTHER);
    });

    it('a collaborator whose own turns are all there is still gets none of the owner-only fields', async () => {
      const world = new World('agent_quick_tool_call');
      readable([]);
      world.run.actorId = 'user-2';
      const stored = conversation(world, { question: { senderId: 'user-2' }, answer: { senderId: 'user-2', content: 'MY answer' } });
      const sink = await watch(world, stored, { audience: 'owner' });
      const last = JSON.stringify(sink.frames().at(-1));
      expect(last).to.include('MY answer');
      for (const leaked of ['SUMMARY-of-everything', 'user-3']) expect(last, leaked).to.not.include(leaked);
    });
  });

  describe('SS0: artifacts reach a shared viewer only when their sources are readable to them', () => {
    const shared = (world: World) => ({
      run: world.run,
      audience: 'shared' as const,
      viewerId: 'user-2',
      authorization: 'Bearer viewer',
      requestId: 'req-share',
    });
    const LEAKS = ['art-q3', 'q3-revenue.csv', 'doc-q3'];
    const cards = (sink: Sink): unknown[] =>
      sink
        .frames()
        .filter((f) => f.type === 'STATE_DELTA')
        .flatMap((f) => f['delta'] as Array<{ path: string; value: unknown }>)
        .filter((op) => op.path === '/artifacts/-')
        .map((op) => op.value);

    it('AN-6: an artifact whose provenance is unknown is a placeholder card and marker; one check per subscription', async () => {
      const world = new World('agent_artifact_marker_answer');
      const sink = new Sink();
      const handle = world.service.open(shared(world), sink);
      await world.runWorker();
      await handle.done;
      expect(world.artifacts.queries).to.deep.equal([{ authorization: 'Bearer viewer', artifactIds: ['art-q3'] }]);
      expect(cards(sink)).to.deep.equal([{ unavailable: true }]);
      expect(sink.body).to.include('::artifact_unavailable');
      for (const leak of LEAKS) expect(sink.body, leak).to.not.include(leak);
      expect(sink.frames().at(-1)!.type).to.equal('RUN_FINISHED');
      const [level, , meta] = world.logged('artifacts.access_checked')[0]!;
      expect(level).to.equal('info');
      expect(meta).to.include({ artifacts: 1, allowed: 0, unverifiable: 1, runId: world.run.runId, surface: 'stream' });
      expect(JSON.stringify(world.log.lines)).to.not.include('art-q3');
    });

    it('a readable artifact keeps its card and its marker', async () => {
      const world = new World('agent_artifact_marker_answer');
      world.artifacts.grant('Bearer viewer', 'art-q3');
      world.commit(Number.MAX_SAFE_INTEGER);
      const sink = new Sink();
      await world.service.open(shared(world), sink).done;
      expect(cards(sink)).to.have.length(1);
      expect(cards(sink)[0]).to.include({ artifactId: 'art-q3', fileName: 'q3-revenue.csv' });
      expect(sink.body).to.include('::artifact[q3-revenue.csv](record:art-q3)');
      expect(sink.body).to.not.include('::artifact_unavailable');
    });

    for (const [name, open, card, marker] of [
      ['a version closed to the viewer is hidden while an earlier one is open', [1], { unavailable: true }, '::artifact_unavailable'],
      ['an open version is shown without the name its closed first one was given', [2], { version: 2, fileName: 'Untitled file' }, '::artifact[Untitled file](record:art-q3)'],
    ] as const) {
      it(name, async () => {
        const world = new World('agent_artifact_marker_answer');
        world.artifacts.grantVersions('Bearer viewer', 'art-q3', open);
        const sink = new Sink();
        const handle = world.service.open(shared(world), sink);
        await world.runWorker();
        await handle.done;
        expect(cards(sink)).to.have.length(1);
        expect(cards(sink)[0]).to.include(card);
        expect(sink.body).to.include(marker);
        expect(sink.body).to.not.include('q3-revenue.csv');
      });
    }

    it('fails closed: a failed check hides the artifact and is logged', async () => {
      const world = new World('agent_artifact_marker_answer');
      world.artifacts.grant('Bearer viewer', 'art-q3');
      world.artifacts.failWith = 'unavailable';
      world.commit(Number.MAX_SAFE_INTEGER);
      const sink = new Sink();
      await world.service.open(shared(world), sink).done;
      for (const leak of LEAKS) expect(sink.body, leak).to.not.include(leak);
      expect(world.logged('artifacts.access_check_failed')[0]![2]).to.include({ reason: 'unavailable', choice: 'hide_artifacts' });
    });

    it('the owner\'s stream makes no check and keeps the artifact', async () => {
      const world = new World('agent_artifact_marker_answer');
      world.commit(Number.MAX_SAFE_INTEGER);
      const sink = new Sink();
      await world.service.open({ run: world.run, audience: 'owner', title: world.journal.query, authorization: 'Bearer owner' }, sink).done;
      expect(world.artifacts.queries).to.deep.equal([]);
      expect(sink.body).to.include('q3-revenue.csv');
      expect(sink.body).to.not.include('::artifact_unavailable');
    });
  });
  it('WP115-FU-2: an ask a held grant covers that Node does not answer is drawn when its grace ends', async function () {
    this.timeout(8_000);
    const world = new World('agent_quick_tool_call');
    const sink = new Sink();
    const handle = world.service.open({ run: world.run, audience: 'owner', title: world.journal.query }, sink);
    world.commit(12);
    await settle();
    const last = world.visible[world.visible.length - 1] as JournalEvent;
    const ts = new Date().toISOString();
    const key = `sha256:${'2'.repeat(64)}`;
    const toolId = 'slack@default/send_message';
    const at = (seq: number, type: string, writer: 'worker' | 'node', data: Record<string, unknown>): JournalEvent =>
      ({ ...last, seq, type, writer, critical: true, data, ts });
    world.visible.push(
      at(13, 'interaction.granted', 'node', { interactionId: 'ix.approve.t0.0', scope: 'conversation', toolId, key, sensitivity: 'private', fromRunId: 'run-sibling' }),
      at(14, 'interaction.explained', 'worker', { interactionId: 'ix.approve.t1.0', rule: 'flow_external_write', toolId, sensitivity: 'private', destination: { label: '#sales', key }, conversationGrant: true }),
      at(15, 'interaction.requested', 'worker', { interactionId: 'ix.approve.t1.0', kind: 'approval', bindingDigest: `sha256:${'1'.repeat(64)}` }),
    );
    world.tail.changed('org-1', world.journal.runId);
    await settle();
    const cards = (): AguiFrame[] => sink.frames().filter((f) => f['name'] === 'approval_requested');
    expect(cards()).to.deep.equal([]);
    await new Promise((resolve) => setTimeout(resolve, 3_200));
    await settle();
    expect(cards().map((f) => (f['value'] as Record<string, unknown>)['interactionId'])).to.deep.equal(['ix.approve.t1.0']);
    handle.close();
  });
});
