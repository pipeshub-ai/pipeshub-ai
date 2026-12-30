import { AttemptClaims } from '../domain/authority';
import { HarnessUnauthorizedError } from '../domain/errors';
import { HarnessRun } from '../domain/execution';
import { LiveFrame, LiveSink } from '../ports/live-bus';
import { LiveBusEraser } from '../ports/session-erasure';
import { ActivityFrame } from '../projection/activity';
import { LiveDelta } from '../projection/frames';

export type LiveChannelName = 'live' | 'activity';

type Buffer<F extends LiveFrame> = LiveSink<F> & LiveBusEraser;

interface RunMark {
  /** Null: erased here before this process heard of its org. */
  orgId: string | null;
  state: 'open' | 'ended' | 'erased';
}

const MAX_MARKS = 50_000;

/**
 * Where the workers of an install without a Redis server hand their live
 * frames (`POST …/internal/runs/{runId}/live`): the in-memory buses this
 * process's streams read. A run's end and its chat's erasure clear its
 * frames, and what its worker still had in flight is then dropped.
 */
export class LiveFrameIngest implements LiveBusEraser {
  /** Least recently touched first. */
  private readonly marks = new Map<string, RunMark>();

  constructor(
    private readonly chat: Buffer<LiveDelta>,
    private readonly activity: Buffer<ActivityFrame>,
  ) {}

  /** `attempt` is the verified token's, and `frames` were decoded for its run; answers how many were taken. */
  publish(
    attempt: Pick<AttemptClaims, 'orgId' | 'runId'>,
    batch:
      | { channel: 'live'; frames: readonly LiveDelta[] }
      | { channel: 'activity'; frames: readonly ActivityFrame[] },
  ): number {
    const mark = this.marks.get(attempt.runId);
    // The buses are keyed by run alone: a run's buffer belongs to the org that first published to it.
    if (
      mark !== undefined &&
      mark.orgId !== null &&
      mark.orgId !== attempt.orgId
    ) {
      throw new HarnessUnauthorizedError(
        'claims',
        'Attempt token is for another run',
      );
    }
    const state = mark?.state ?? 'open';
    this.mark(attempt.runId, { orgId: attempt.orgId, state });
    if (state === 'erased') return 0;
    if (batch.channel === 'live') {
      if (state === 'ended') return 0;
      for (const frame of batch.frames) this.chat.publish(frame);
      return batch.frames.length;
    }
    // A run's suggested next questions follow its end.
    const taken =
      state === 'ended'
        ? batch.frames.filter((frame) => frame.kind === 'followups')
        : batch.frames;
    for (const frame of taken) this.activity.publish(frame);
    return taken.length;
  }

  /** The run's end is in the journal, which has all its live text. */
  ended(run: Pick<HarnessRun, 'orgId' | 'runId'>): void {
    if (this.marks.get(run.runId)?.state === 'erased') return;
    this.mark(run.runId, { orgId: run.orgId, state: 'ended' });
    void this.chat.erase([run.runId]);
    void this.activity.erase([run.runId]);
  }

  async erase(runIds: readonly string[]): Promise<number> {
    for (const runId of runIds) {
      this.mark(runId, {
        orgId: this.marks.get(runId)?.orgId ?? null,
        state: 'erased',
      });
    }
    return (
      (await this.chat.erase(runIds)) + (await this.activity.erase(runIds))
    );
  }

  private mark(runId: string, mark: RunMark): void {
    this.marks.delete(runId);
    this.marks.set(runId, mark);
    for (const oldest of this.marks.keys()) {
      if (this.marks.size <= MAX_MARKS) break;
      this.marks.delete(oldest);
    }
  }
}
