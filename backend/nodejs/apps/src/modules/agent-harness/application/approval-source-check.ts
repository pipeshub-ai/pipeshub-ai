import { pinnedByHost } from '../domain/admission';
import { pipeshub } from '../domain/child-runs';
import { HarnessUnavailableError } from '../domain/errors';
import { childOf, type HarnessRun } from '../domain/execution';
import {
  readsAsAgent,
  recordsReadAsPerson,
  type RecordSource,
} from '../domain/sources-read';
import {
  MAX_LABEL_CHILD_DEPTH,
  memoryLabels,
  parseTurnLabel,
  spawnedChildren,
  type TurnLabel,
} from '../domain/turn-labels';
import type { ExecutionStore } from '../ports/execution-store';
import type { JournalRecordIndex } from '../ports/journal-record-index';
import type { ActorAuthority } from '../ports/schedules';
import { sourceKey } from '../projection/citation-source';
import type { ExecutionService } from './execution-service';
import type { SharedCitationService } from './shared-citations';

export interface ApprovalSourceCheckDependencies {
  executions: Pick<ExecutionService, 'runEvents'>;
  runs: Pick<
    ExecutionStore,
    'historyLabels' | 'readClaimSubject' | 'sessionRunParents'
  >;
  /** Which runs' journals still hold a record's text. */
  held: Pick<JournalRecordIndex, 'find'>;
  access: Pick<SharedCitationService, 'checkTurns'>;
  /** Mints the credential the check is made with: the run's person's own, whoever decides. */
  actors: Pick<ActorAuthority, 'authorize'> | undefined;
}

/** The records a label names. A live item is left out: it was read with a sign-in at its source, not by a record's access. */
const recordsOf = (label: TurnLabel | null | undefined): RecordSource[] =>
  (label?.sources ?? []).filter(
    (source): source is RecordSource => source.kind !== 'live',
  );

/** Of what the chat's earlier turns read, what `run`'s model was given: all of it, unless some answers were left out. */
const givenTo = (
  run: HarnessRun,
  seen: readonly RecordSource[],
): readonly RecordSource[] => {
  if (run.historyWithheld !== true) return seen;
  const { recordIds = [], read = [] } = run.sourcesGiven ?? {};
  const given = new Set([...recordIds, ...read]);
  return seen.filter(({ recordId }) => given.has(recordId));
};

/**
 * An approval grants no access the run's person has since lost. Before a held call runs, every record the run was built
 * on is asked about again, as that person now: what it and its children read, what the memories they were given were
 * made from, and what the earlier turns its model saw had read. One they can no longer open, or that was deleted,
 * stops the call.
 *
 * Only a loss stops it, so only what they could open when it was read (`recordsReadAsPerson`). A label of the
 * conversation (an earlier turn's, a parent's) does not say who read what it names, and still names the folders a
 * listing showed and the deleted records whose text is gone from the chat: what it names counts only while a journal of
 * the conversation confirms it. An unknown label names nothing and is not held against them.
 */
export class ApprovalSourceCheck {
  constructor(private readonly deps: ApprovalSourceCheckDependencies) {}

  /** Rejects when it cannot be told now: an outage is not a loss, and nothing is approved meanwhile. */
  async lost(run: HarnessRun): Promise<boolean> {
    const own = await this.readBy(run.orgId, run.runId, 0);
    const seen = givenTo(run, (await this.labelsSeen(run)).flatMap(recordsOf));
    const sources = new Map(
      [...own, ...seen].map((source) => [sourceKey(source), source]),
    );
    if (sources.size === 0) return false;
    const person = await this.deps.actors?.authorize(run.orgId, run.actorId);
    // Their account is removed or switched off: they open nothing any more.
    if (person !== undefined && 'refused' in person) return true;
    const readable = await this.deps.access.checkTurns(
      {
        authorization: person?.authorization,
        orgId: run.orgId,
        userId: run.actorId,
        sessionId: run.sessionId,
        runId: run.runId,
        surface: 'approval',
      },
      [...sources].map(([id, source]) => ({
        id,
        label: { complete: true, sources: [source] },
      })),
      'approve_nothing',
    );
    if (!(readable instanceof Set)) {
      // Whatever the answer were, what a service agent's chat read before stops nothing (`readInConversation`).
      if (own.length === 0 && (await this.inServiceAgentChat(run)))
        return false;
      throw new HarnessUnavailableError(
        'Access to what this action used cannot be checked now, so nothing was approved. Try again.',
      );
    }
    // Readable in any way it was read: by their own access, or through a publication.
    const open = new Set<string>();
    for (const [key, source] of sources)
      if (readable.has(key)) open.add(source.recordId);
    const closed = (read: readonly RecordSource[]): Set<string> =>
      new Set(
        read.map(({ recordId }) => recordId).filter((id) => !open.has(id)),
      );
    return (
      closed(own).size > 0 || (await this.readInConversation(run, closed(seen)))
    );
  }

  /** What `runId` and its children read as their person, and what the memories they were given were made from. */
  private async readBy(
    orgId: string,
    runId: string,
    depth: number,
  ): Promise<RecordSource[]> {
    const events = await this.deps.executions.runEvents(orgId, runId);
    const read = [
      ...recordsReadAsPerson(events, runId),
      ...memoryLabels(events, runId).flatMap(recordsOf),
    ];
    if (depth >= MAX_LABEL_CHILD_DEPTH) return read;
    for (const child of spawnedChildren(events, runId))
      read.push(...(await this.readBy(orgId, child, depth + 1)));
    return read;
  }

  /**
   * The labels of the turns before `run`'s, none where its host chose them (`pinnedByHost`): a child's is what its
   * parent had when it asked for it.
   */
  private async labelsSeen(run: HarnessRun): Promise<Array<TurnLabel | null>> {
    if (childOf(run) === null)
      return pinnedByHost(run) ? [] : this.deps.runs.historyLabels(run);
    const spec = (await this.deps.runs.readClaimSubject(run.orgId, run.runId))
      ?.pinned?.spec;
    return spec === undefined
      ? []
      : [parseTurnLabel(pipeshub(spec)?.inheritedLabel)];
  }

  /** Whether a journal of `run`'s conversation still holds the text of one of `recordIds`, read as its person. */
  private async readInConversation(
    run: HarnessRun,
    recordIds: ReadonlySet<string>,
  ): Promise<boolean> {
    // The agent first: what a service agent's chat read, the index may name in every chat of the organization.
    if (recordIds.size === 0 || (await this.inServiceAgentChat(run)))
      return false;
    const refs = await this.deps.held.find(run.orgId, [...recordIds]);
    return refs.some((ref) => ref.sessionId === run.sessionId);
  }

  /**
   * Whether the chat's agent reads as itself, as a service agent does. An agent never stops being one, so what this
   * run read says so; where it read nothing, one other run of the chat that read as the agent is enough.
   */
  private async inServiceAgentChat(run: HarnessRun): Promise<boolean> {
    if (run.agentKey === undefined) return false;
    const asAgent = async (runId: string): Promise<boolean | undefined> =>
      readsAsAgent(
        await this.deps.executions.runEvents(run.orgId, runId),
        runId,
      );
    const own = await asAgent(run.runId);
    if (own !== undefined) return own;
    for (const { runId } of await this.deps.runs.sessionRunParents(
      run.orgId,
      run.sessionId,
    ))
      if (await asAgent(runId)) return true;
    return false;
  }
}
