import type { HarnessRun } from '../domain/execution';
import type { RecordReadAccess } from '../ports/record-access';
import type { ActorAuthority } from '../ports/schedules';
import { sourceKey } from '../projection/citation-source';
import type { ExecutionService } from './execution-service';
import {
  harnessLogMeta,
  HarnessLogger,
  runLogFields,
  silentHarnessLogger,
} from './harness-log';

/**
 * `denied`: the actor can no longer open a source the run used; `gone`: a record it used no longer exists;
 * `unchecked`: it could not be confirmed that they can (the check could not be made, or the authority was silent).
 */
export type SourceLoss = 'denied' | 'gone' | 'unchecked';

/** The approval check is on the way to the person's click: it gives up soon and fails closed. */
export const SOURCE_CHECK_TIMEOUT_MS = 5000;

/** How long the run actor's own credential, minted to check a decision nobody made with theirs, lives. */
export const SOURCE_CHECK_CREDENTIAL_TTL_S = 60;

/**
 * W-04: before a held call runs on an approval, every source its run used (`ExecutionService.sourcesUsed`: what its
 * tools and its children's read, and what the answers its model saw were built on) is read again with the run actor's
 * access now, as the conversation's own view judges its asker's earlier answers:
 * - a record they can no longer open (access revoked, a team or group left, its collection unshared, its connector
 *   gone) refuses it, and so does one that no longer exists;
 * - a live item they can no longer open refuses it; one the authority cannot place (no indexed copy) has no check
 *   that could decide it and is let through, as a result of their own sign-in is;
 * - a check that cannot be made (the journal or labels unread, its tools' reads past what is kept, no credential to
 *   check with, the authority down or silent on a source) refuses it;
 * - what no label names (an earlier run with no label, or an incomplete one) is not held against them, as their own
 *   answers with no label are not on the conversation's view; what those labels do name is checked.
 */
export class ApprovalSourceCheck {
  constructor(
    private readonly executions: Pick<ExecutionService, 'sourcesUsed'>,
    private readonly records: RecordReadAccess,
    /** Mints the run actor's own credential when the decision brings none of theirs; absent, such a check fails. */
    private readonly actors?: Pick<ActorAuthority, 'authorize'>,
    private readonly logger: HarnessLogger = silentHarnessLogger,
  ) {}

  /**
   * Null when the run's actor may still read everything the run used that a check can decide (or it used nothing).
   * `credential`: the actor's own, when they are the one deciding now. Never rejects: a failure is `unchecked`.
   */
  async lost(run: HarnessRun, credential?: string): Promise<SourceLoss | null> {
    try {
      const { sources, truncated } = await this.executions.sourcesUsed(run);
      // More records than are kept were read: those past the cut could not be checked.
      if (truncated) return 'unchecked';
      if (sources.length === 0) return null;
      const authorization = credential ?? (await this.minted(run));
      if (authorization === null) return 'unchecked';
      const statuses = await this.records.decide({
        authorization,
        sources,
        timeoutMs: SOURCE_CHECK_TIMEOUT_MS,
      });
      let loss: SourceLoss | null = null;
      for (const source of sources) {
        const status = statuses.get(sourceKey(source));
        if (status === 'denied') return 'denied';
        if (status === 'readable') continue;
        if (status === 'unresolved') {
          if (source.kind !== 'live') loss = 'gone';
        } else {
          loss ??= 'unchecked';
        }
      }
      return loss;
    } catch (error) {
      this.logger.warn(
        'interaction.source_check_failed',
        harnessLogMeta('interaction.source_check_failed', {
          ...runLogFields(run),
          errorType: error instanceof Error ? error.name : typeof error,
          choice: 'refuse',
        }),
      );
      return 'unchecked';
    }
  }

  private async minted(run: HarnessRun): Promise<string | null> {
    if (this.actors === undefined) return null;
    const minted = await this.actors.authorize(run.orgId, run.actorId, {
      ttlS: SOURCE_CHECK_CREDENTIAL_TTL_S,
    });
    return 'authorization' in minted ? minted.authorization : null;
  }
}
