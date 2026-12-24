/**
 * Live frames without a Redis server: a worker posts them to the internal
 * listener, and this process's streams read them from memory.
 */
import { expect } from 'chai';
import fs from 'node:fs';
import path from 'node:path';
import { Container } from 'inversify';
import { InMemoryJournalTail } from '../../../src/modules/agent-harness/adapters/in-memory-journal-tail';
import { InMemoryLiveBus } from '../../../src/modules/agent-harness/adapters/in-memory-live-bus';
import { InMemoryRecordReadAccess } from '../../../src/modules/agent-harness/adapters/in-memory-record-access';
import { AGENT_HARNESS_EXECUTION_SERVICE } from '../../../src/modules/agent-harness/composition';
import { bindRunViews } from '../../../src/modules/agent-harness/binders/session-views';
import { ATTEMPT_TOKEN_SLACK_MS } from '../../../src/modules/agent-harness/domain/authority';
import { JournalEvent } from '../../../src/modules/agent-harness/domain/journal';
import { LiveFrame } from '../../../src/modules/agent-harness/ports/live-bus';
import { ActivityFrame } from '../../../src/modules/agent-harness/projection/activity';
import { AguiFrame, LiveDelta } from '../../../src/modules/agent-harness/projection/frames';
import {
  MAX_LIVE_FRAME_CHARS,
  MAX_LIVE_FRAMES_PER_POST,
} from '../../../src/modules/agent-harness/transport/live-frames-controller';
import { parseSse, readJournal, rechunked } from '../../contracts/support/durable';
import { describeLiveBusContract, liveDelta } from './support/live-bus-contract';
import { LiveFramesHttp, startLiveFramesHttp, wireFrame } from './support/live-frames-http';
import { STREAM_ORG, startStreamHttp, streamRun } from './support/stream-http';

const VECTORS = path.join(__dirname, '..', '..', '..', '..', '..', '..', 'contracts', 'harness', 'vectors');

interface Vector<F> {
  frames: Array<{ frame: F; fields: Record<string, string> }>;
  rejected: Array<{ fields: Record<string, string> }>;
}
const vector = <F>(name: string): Vector<F> => JSON.parse(fs.readFileSync(path.join(VECTORS, name), 'utf8')) as Vector<F>;

const started = (runId: string): ActivityFrame => ({
  runId,
  fence: 1,
  modelAttempt: 0,
  n: 1,
  kind: 'command_started',
  data: { commandId: 'c1', source: 'run_code', command: 'ls', startedAt: 1, attemptId: 'att-1' },
});
const followups = (runId: string): ActivityFrame => ({
  runId,
  fence: 1,
  modelAttempt: 0,
  n: 0,
  kind: 'followups',
  data: { items: [{ text: 'And next?' }] },
});

describeLiveBusContract('in-memory, filled by the worker route', async () => {
  const http = await startLiveFramesHttp();
  return {
    bus: http.chat,
    publish: async (delta) => {
      const response = await http.post('live', [delta]);
      expect(response.status, await response.text()).to.equal(200);
    },
    expire: async (runId) => {
      http.chat.expire(runId);
    },
    unreachable: async () => {
      const broken = new InMemoryLiveBus();
      broken.failing = new Error('live bus unreachable');
      return broken;
    },
    close: () => http.close(),
  };
});

describe('agent-harness live frames: the worker route', () => {
  let http: LiveFramesHttp;
  beforeEach(async () => {
    http = await startLiveFramesHttp();
  });
  afterEach(async () => {
    await http.close();
  });

  const body = (frames: ReadonlyArray<Record<string, string>>, over: Record<string, unknown> = {}): string =>
    JSON.stringify({ attemptId: 'att-1', fence: 1, channel: 'live', frames, ...over });
  const one = [wireFrame(liveDelta('run-1', 1))];
  const held = async (runId = 'run-1'): Promise<number> =>
    (await http.chat.read(runId)).deltas.length + (await http.activity.read(runId)).deltas.length;

  for (const [channel, name] of [
    ['live', 'livebus-frames.json'],
    ['activity', 'activity-frames.json'],
  ] as const) {
    it(`takes every frame of ${name} and none it rejects`, async () => {
      const doc = vector<LiveFrame>(name);
      const bus = channel === 'live' ? http.chat : http.activity;
      for (const { frame, fields } of doc.frames) {
        expect(wireFrame(frame)).to.deep.equal(fields);
        expect((await http.post(channel, [frame])).status).to.equal(200);
        const { deltas } = await bus.read(frame.runId);
        expect(deltas[deltas.length - 1]).to.deep.equal(frame);
      }
      expect(doc.rejected).to.not.be.empty;
      for (const { fields } of doc.rejected) {
        const fence = Number(fields['f']);
        const bearer = await http.token({ runId: 'run-rejected', fence });
        const reply = await http.send('run-rejected', bearer, body([fields], { attemptId: `att-${String(fence)}`, fence, channel }));
        expect(reply.status, JSON.stringify(fields)).to.equal(400);
      }
      expect(await held('run-rejected')).to.equal(0);
    });
  }

  it('a frame of one channel is refused on the other', async () => {
    expect((await http.post('activity', [liveDelta('run-1', 1)])).status).to.equal(400);
    expect((await http.post('live', [started('run-1')])).status).to.equal(400);
    expect(await held()).to.equal(0);
  });

  it('refuses a caller without an attempt token of this run', async () => {
    const otherRun = await http.token({ runId: 'run-2' });
    for (const bearer of [null, 'not-a-token', http.workerCredential, otherRun]) {
      expect((await http.send('run-1', bearer, body(one))).status).to.equal(401);
    }
    expect(await held()).to.equal(0);
    expect(await held('run-2')).to.equal(0);
  });

  it("refuses another organization's token, for its own run and for a run of the same id", async () => {
    expect((await http.post('live', [liveDelta('run-1', 1)])).status).to.equal(200);
    const theirs = await http.token({ runId: 'run-9', orgId: 'org-2' });
    expect((await http.send('run-1', theirs, body(one))).status).to.equal(401);
    expect((await http.post('live', [liveDelta('run-1', 2)], 'org-2')).status).to.equal(401);
    expect((await http.post('activity', [started('run-1')], 'org-2')).status).to.equal(401);
    expect((await http.chat.read('run-1')).deltas).to.deep.equal([liveDelta('run-1', 1)]);
    expect((await http.activity.read('run-1')).deltas).to.deep.equal([]);
  });

  it('takes run and organization from the token, never from the body', async () => {
    const bearer = await http.token({ runId: 'run-1' });
    for (const named of [{ orgId: 'org-2' }, { runId: 'run-2' }]) {
      expect((await http.send('run-1', bearer, body(one, named))).status).to.equal(400);
    }
    expect((await http.send('run-1', bearer, body([{ ...one[0]!, runId: 'run-2' }]))).status).to.equal(400);
    expect((await held()) + (await held('run-2'))).to.equal(0);
  });

  it("refuses a fence or an attempt that is not the token's, in the body or on any one frame", async () => {
    const bearer = await http.token({ runId: 'run-1', fence: 2 });
    const mine = { attemptId: 'att-2', fence: 2 };
    const at = (fence: number) => wireFrame(liveDelta('run-1', 1, { fence }));
    for (const sent of [
      body([at(2)], { ...mine, fence: 3 }),
      body([at(2)], { ...mine, attemptId: 'att-1' }),
      body([at(2), at(1)], mine),
      body([at(3)], mine),
    ]) {
      expect((await http.send('run-1', bearer, sent)).status).to.equal(401);
    }
    expect(await held()).to.equal(0);
    expect((await http.send('run-1', bearer, body([at(2)], mine))).status).to.equal(200);
  });

  it('refuses an expired token', async () => {
    const bearer = await http.token({ runId: 'run-1' });
    http.advance(60_000 + ATTEMPT_TOKEN_SLACK_MS + 1_000);
    expect((await http.send('run-1', bearer, body(one))).status).to.equal(401);
    expect(await held()).to.equal(0);
  });

  it('refuses what is malformed, too many or too large, whole', async () => {
    const bearer = await http.token({ runId: 'run-1' });
    const frame = one[0]!;
    const many = Array.from({ length: MAX_LIVE_FRAMES_PER_POST + 1 }, (_, i) => wireFrame(liveDelta('run-1', i + 1)));
    for (const sent of [
      body([]),
      body(many),
      body(one, { channel: 'other' }),
      body([frame, { ...frame, k: 'made_up' }]),
      body([frame, { ...frame, n: '-1' }]),
      body([frame, { ...frame, n: '1e3' }]),
      body([frame, { ...frame, d: '[1]' }]),
      body([{ ...frame, d: JSON.stringify({ text: 'x'.repeat(MAX_LIVE_FRAME_CHARS) }) }]),
    ]) {
      expect((await http.send('run-1', bearer, sent)).status, sent.slice(0, 120)).to.equal(400);
    }
    expect((await http.send('run-1', bearer, body(one, { pad: 'x'.repeat(1024 * 1024) }))).status).to.equal(413);
    expect(await held()).to.equal(0);
    expect((await http.send('run-1', bearer, body(many.slice(1)))).status).to.equal(200);
    expect(await held()).to.equal(MAX_LIVE_FRAMES_PER_POST);
  });

  it("a run's end clears both channels; later only its suggested questions are taken", async () => {
    let end: ((run: unknown) => void) | undefined;
    const container = new Container();
    container.bind(AGENT_HARNESS_EXECUTION_SERVICE).toConstantValue({
      onRunEnded: (listener: (run: unknown) => void) => {
        end = listener;
      },
    });
    bindRunViews({ container, dependencies: { liveFrames: http.ingest } } as never);
    await http.post('live', [liveDelta('run-1', 1)]);
    await http.post('activity', [started('run-1')]);
    await http.post('live', [liveDelta('run-2', 1)]);
    expect(await held()).to.equal(2);

    end!({ orgId: 'org-1', runId: 'run-1', status: 'completed' });
    expect(await held()).to.equal(0);
    expect(await held('run-2')).to.equal(1);

    for (const reply of [await http.post('live', [liveDelta('run-1', 2)]), await http.post('activity', [started('run-1')])]) {
      expect(await reply.json()).to.deep.equal({ accepted: 0 });
    }
    await http.post('activity', [followups('run-1')]);
    expect((await http.activity.read('run-1')).deltas).to.deep.equal([followups('run-1')]);
    expect((await http.chat.read('run-1')).deltas).to.deep.equal([]);
  });

  it("erasing a chat clears its runs' frames, and what their workers still send is not kept", async () => {
    await http.post('live', [liveDelta('run-1', 1)]);
    await http.post('activity', [started('run-1')]);
    expect(await http.ingest.erase(['run-1'])).to.equal(2);
    await http.post('live', [liveDelta('run-1', 2)]);
    await http.post('activity', [started('run-1'), followups('run-1')]);
    http.ingest.ended({ orgId: 'org-1', runId: 'run-1' });
    await http.post('activity', [followups('run-1')]);
    expect(await held()).to.equal(0);
  });
});

describe('agent-harness live frames: from the worker route to the browser', () => {
  const recorded = rechunked(readJournal('chat_answer_with_citations'), 6);
  const lastSample = Math.max(...recorded.live.map((d) => d.frame.modelAttempt));
  const answer = recorded.live.filter((d) => d.frame.modelAttempt === lastSample && d.frame.kind === 'text_delta');
  const before = answer[0]!.afterSeq;
  let worker: LiveFramesHttp;
  let events: JournalEvent[];
  let tail: InMemoryJournalTail;
  let browser: Awaited<ReturnType<typeof startStreamHttp>>;

  const serve = (bus: InMemoryLiveBus) =>
    startStreamHttp({
      journal: { ...recorded, events },
      run: { ...streamRun(recorded), agentKey: undefined } as never,
      records: new InMemoryRecordReadAccess().grant('Bearer owner', 'rec-refund'),
      citations: [],
      chat: true,
      live: { bus, tail },
    });

  beforeEach(async () => {
    worker = await startLiveFramesHttp();
    tail = new InMemoryJournalTail();
    events = recorded.events.filter((e) => e.seq <= before);
    browser = await serve(worker.chat);
  });
  afterEach(async () => {
    await browser.close();
    await worker.close();
  });

  const url = `/conversations/${recorded.sessionId}/runs/${recorded.runId}/stream`;
  const finish = (): void => {
    events.push(...recorded.events.filter((e) => e.seq > before));
    tail.changed(STREAM_ORG, recorded.runId);
  };
  const post = async (deltas: readonly LiveDelta[]): Promise<void> => {
    for (const delta of deltas) {
      expect((await worker.post('live', [delta], STREAM_ORG)).status).to.equal(200);
    }
  };

  /** Reads the stream as it arrives. */
  const open = async () => {
    const reply = await browser.get(url, 'owner');
    expect(reply.status).to.equal(200);
    const reader = reply.body!.getReader();
    const decoder = new TextDecoder();
    let received = '';
    const frames = (): AguiFrame[] => parseSse(received.slice(0, received.lastIndexOf('\n\n') + 2)).map((f) => f.frame);
    const until = async (enough: (frames: AguiFrame[]) => boolean): Promise<AguiFrame[]> => {
      while (!enough(frames())) {
        const { done, value } = await reader.read();
        if (done) break;
        received += decoder.decode(value, { stream: true });
      }
      return frames();
    };
    return { until, end: () => until(() => false) };
  };
  const pieces = (frames: AguiFrame[]): string[] =>
    frames.filter((f) => f.type === 'TEXT_MESSAGE_CONTENT').map((f) => String(f['delta']));
  const whole = answer.map((d) => String(d.frame.data.text)).join('');

  it('the answer arrives in several pieces before it is committed, then ends as the journal has it', async () => {
    expect(answer.length).to.be.greaterThan(2);
    const stream = await open();
    await post(answer.map((d) => d.frame));
    const live = pieces(await stream.until((frames) => pieces(frames).length >= answer.length));
    expect(live.length).to.be.greaterThan(2);
    expect(live.join('')).to.equal(whole);
    finish();
    const all = await stream.end();
    expect(all[all.length - 1]!.type).to.equal('RUN_FINISHED');
    expect(pieces(all).join('')).to.equal(whole);
  });

  it('nobody but who may watch the run is sent a frame', async () => {
    await post(answer.map((d) => d.frame));
    expect((await browser.get(url, 'stranger')).status).to.equal(404);
    const shared = browser.get(url, 'viewer');
    finish();
    expect(pieces(parseSse(await (await shared).text()).map((f) => f.frame))).to.deep.equal([]);
  });

  it('a viewer on a process no frame reached, or one that joined midway, gets the answer from the journal', async () => {
    const partial = new InMemoryLiveBus();
    for (const bus of [new InMemoryLiveBus(), partial]) {
      events = recorded.events.filter((e) => e.seq <= before);
      await browser.close();
      browser = await serve(bus);
      const stream = await open();
      if (bus === partial) for (const d of answer.slice(2)) bus.publish(d.frame);
      finish();
      const all = await stream.end();
      expect(all[all.length - 1]!.type).to.equal('RUN_FINISHED');
      expect(all.some((f) => f.type === 'RUN_ERROR')).to.equal(false);
      expect(pieces(all).join('')).to.equal(whole);
    }
  });
});
