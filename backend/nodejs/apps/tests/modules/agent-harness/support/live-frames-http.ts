/**
 * The worker's live-frame route over real HTTP: the internal listener's own
 * app with the real attempt-token authority, filling the in-memory buses an
 * install without a Redis server streams from.
 */
import 'reflect-metadata';
import { AddressInfo } from 'node:net';
import { Server } from 'node:http';
import { Container } from 'inversify';
import { InMemoryConfigDocumentStore } from '../../../../src/modules/agent-harness/adapters/in-memory-config-document-store';
import {
  ACTIVITY_BUFFER_FRAMES,
  InMemoryLiveBus,
} from '../../../../src/modules/agent-harness/adapters/in-memory-live-bus';
import { RunReader } from '../../../../src/modules/agent-harness/application/harness-authority';
import { LiveFrameIngest } from '../../../../src/modules/agent-harness/application/live-frame-ingest';
import {
  AGENT_HARNESS_LIVE_FRAMES,
} from '../../../../src/modules/agent-harness/binders/tokens';
import {
  AGENT_HARNESS_AUTHORITY,
  AGENT_HARNESS_EXECUTION_SERVICE,
  createHarnessAuthority,
} from '../../../../src/modules/agent-harness/composition';
import { HarnessRun } from '../../../../src/modules/agent-harness/domain/execution';
import { LiveFrame } from '../../../../src/modules/agent-harness/ports/live-bus';
import {
  ACTIVITY_LIVE_CHANNEL,
  ActivityFrame,
} from '../../../../src/modules/agent-harness/projection/activity';
import { createAgentHarnessInternalApp } from '../../../../src/modules/agent-harness/transport/internal-listener';
import { AGENT_HARNESS_INTERNAL_PREFIX } from '../../../../src/modules/agent-harness/transport/internal-routes';

export const LIVE_ORG = 'org-1';
const LEASE_MS = 60_000;

/** As `encode_frame` in app/harness/livebus.py. */
export const wireFrame = (frame: LiveFrame): Record<string, string> => ({
  v: '1',
  f: String(frame.fence),
  a: String(frame.modelAttempt),
  n: String(frame.n),
  k: frame.kind,
  d: JSON.stringify(frame.data),
});

export interface LiveFramesHttp {
  chat: InMemoryLiveBus;
  activity: InMemoryLiveBus<ActivityFrame>;
  ingest: LiveFrameIngest;
  workerCredential: string;
  advance(ms: number): void;
  token(run: { runId: string; orgId?: string; fence?: number }): Promise<string>;
  /** Posts `body` as it is; null: without a credential. */
  send(runId: string, bearer: string | null, body: string): Promise<Response>;
  /** What the worker of `frames`' attempt posts, with that attempt's token. */
  post(channel: 'live' | 'activity', frames: readonly LiveFrame[], orgId?: string): Promise<Response>;
  close(): Promise<void>;
}

export async function startLiveFramesHttp(): Promise<LiveFramesHttp> {
  let now = Date.UTC(2026, 9, 10);
  const stores = {
    workerCredential: new InMemoryConfigDocumentStore<never>(),
    attemptSigningKeys: new InMemoryConfigDocumentStore<never>(),
    attemptPublicKeys: new InMemoryConfigDocumentStore<never>(),
  };
  const runs: RunReader = { get: () => Promise.resolve(null) };
  const authority = createHarnessAuthority(stores as never, runs as never, { now: () => now });
  await authority.provision(null);
  const chat = new InMemoryLiveBus();
  const activity = new InMemoryLiveBus<ActivityFrame>(ACTIVITY_BUFFER_FRAMES, ACTIVITY_LIVE_CHANNEL);
  const ingest = new LiveFrameIngest(chat, activity);
  const container = new Container();
  container.bind(AGENT_HARNESS_AUTHORITY).toConstantValue(authority);
  container.bind(AGENT_HARNESS_EXECUTION_SERVICE).toConstantValue({});
  container.bind(AGENT_HARNESS_LIVE_FRAMES).toConstantValue(ingest);
  const app = createAgentHarnessInternalApp(container);
  const server = await new Promise<Server>((resolve) => {
    const listening = app.listen(0, '127.0.0.1', () => resolve(listening));
  });
  const base = `http://127.0.0.1:${String((server.address() as AddressInfo).port)}${AGENT_HARNESS_INTERNAL_PREFIX}`;

  const token: LiveFramesHttp['token'] = async ({ runId, orgId = LIVE_ORG, fence = 1 }) =>
    (
      await authority.issueFor(
        { runId, orgId, fence, attemptId: `att-${String(fence)}`, workerId: 'worker-a' } as HarnessRun,
        LEASE_MS,
      )
    ).token;
  const send: LiveFramesHttp['send'] = (runId, bearer, body) =>
    fetch(`${base}/runs/${runId}/live`, {
      method: 'POST',
      headers: { 'content-type': 'application/json', ...(bearer !== null ? { authorization: `Bearer ${bearer}` } : {}) },
      body,
    });
  return {
    chat,
    activity,
    ingest,
    workerCredential: (await authority.credentialFor('worker')) as string,
    advance: (ms) => {
      now += ms;
    },
    token,
    send,
    post: async (channel, frames, orgId) => {
      const { runId, fence } = frames[0]!;
      return send(
        runId,
        await token({ runId, fence, ...(orgId !== undefined ? { orgId } : {}) }),
        JSON.stringify({ attemptId: `att-${String(fence)}`, fence, channel, frames: frames.map(wireFrame) }),
      );
    },
    close: () =>
      new Promise((resolve) => {
        server.closeAllConnections();
        server.close(() => resolve());
      }),
  };
}
