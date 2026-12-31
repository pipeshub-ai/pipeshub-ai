import 'reflect-metadata';
import { expect } from 'chai';
import type { JournalEvent } from '../../../../src/modules/agent-harness/domain/journal';
import {
  RunProjector,
  WAITING_CAPABILITY,
} from '../../../../src/modules/agent-harness/projection/run-projector';
import { failedBeforeStarting, runFailure } from '../../../../src/modules/agent-harness/projection/transcript';
import type { Timeline } from '../../../../src/modules/agent-harness/projection/timeline';

/**
 * A granted toolset whose saved settings cannot build its client ends the run at once as `toolset_misconfigured`,
 * with the worker's words naming the toolset and who must fix what (before, the run waited about ten minutes and
 * then said only that a tool was no longer available).
 */
describe('toolset_misconfigured: the person reads which toolset and what to fix', () => {
  const failed = (errorType: string, message?: string, turns: unknown[] = []): Timeline =>
    ({
      end: { status: 'failed', errorType, ...(message !== undefined ? { message } : {}) },
      approvals: [],
      turns,
      questions: [],
      answer: null,
    }) as unknown as Timeline;

  const words =
    "Jira isn't set up: an admin must add the site URL in Workspace → Actions. This task did not start.";

  it("relays the worker's message", () => {
    expect(runFailure(failed('toolset_misconfigured', words))).to.deep.equal({
      code: 'toolset_misconfigured',
      message: words,
    });
  });

  it('ends a run that never started with the error alone, as a model that cannot start does', () => {
    expect(failedBeforeStarting(failed('toolset_misconfigured', words))).to.equal(true);
  });

  it('without a message it still says who can fix it, never the generic line', () => {
    const { message } = runFailure(failed('toolset_misconfigured'));
    expect(message).to.match(/isn't set up/);
    expect(message).to.match(/admin/);
    expect(message).to.not.equal(runFailure(failed('no_such_code')).message);
  });
});

describe('two_connections_of_one_app: the run ends at once and says to ask again', () => {
  const failed = (message?: string): Timeline =>
    ({
      end: { status: 'failed', errorType: 'two_connections_of_one_app', ...(message !== undefined ? { message } : {}) },
      approvals: [],
      turns: [],
      questions: [],
      answer: null,
    }) as unknown as Timeline;
  const words =
    "This task was set up with two Jira connections, which can't be used together, so nothing was done. Send your message again.";

  it("relays the worker's message, as a run that never started", () => {
    expect(runFailure(failed(words))).to.deep.equal({ code: 'two_connections_of_one_app', message: words });
    expect(failedBeforeStarting(failed(words))).to.equal(true);
  });

  it('without a message it still says what to do', () => {
    expect(runFailure(failed()).message).to.match(/two connections of one app.*Send your message again/);
  });
});

describe('capability_wait: the person sees what the run waits for, not "Waiting to start"', () => {
  const RUN = 'run-cap';
  let seq = 0;
  const event = (type: string, data: Record<string, unknown>): JournalEvent =>
    ({
      orgId: 'org-1', sessionId: 'ses-1', streamId: 'ses-1', seq: (seq += 1), runId: RUN, attemptId: `${RUN}.a1`,
      fence: 1, type, schemaVersion: 1, critical: true, ts: `2026-12-13T12:00:0${seq}.000Z`, writer: 'worker',
      visibility: 'owner', data,
    }) as JournalEvent;

  it('projects run.yielded{capability_wait} as the waiting_capability status with its notBefore', () => {
    seq = 0;
    const frames = new RunProjector({
      runId: RUN, sessionId: 'ses-1', conversationId: 'conv-1', goal: 'q', audience: 'owner',
    }).project([
      event('run.claimed', { fence: 1 }),
      event('run.yielded', { notBefore: '2026-12-13T12:00:32.000Z', reason: 'capability_wait' }),
    ]);
    const snapshots = frames
      .map((f) => (f as { frame?: Record<string, unknown> }).frame ?? (f as Record<string, unknown>))
      .filter((f) => f['type'] === 'STATE_SNAPSHOT')
      .map((f) => f['snapshot'] as Record<string, unknown>);
    const waits = snapshots.filter((s) => s['status'] === WAITING_CAPABILITY);
    expect(WAITING_CAPABILITY).to.equal('waiting_capability');
    expect(waits.map((s) => s['retry_at'])).to.deep.equal(['2026-12-13T12:00:32.000Z']);
  });
});
