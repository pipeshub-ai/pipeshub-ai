import { performance } from 'perf_hooks';
import { ArtifactDecision, ArtifactReadAccess } from '../ports/artifact-access';
import {
  RecordAccessUnavailableError,
  SourceStatus,
} from '../ports/record-access';
import {
  ArtifactAccess,
  messageArtifactIds,
  OpenVersions,
} from '../projection/artifact-access';
import {
  elapsedMs,
  harnessLogMeta,
  HarnessLogger,
  silentHarnessLogger,
} from './harness-log';
import { CheckUnavailable, CitationViewer } from './shared-citations';

type Tally = Record<'allowed' | 'denied' | 'unverifiable', number>;

const TALLY_OF: Record<SourceStatus, keyof Tally> = {
  readable: 'allowed',
  denied: 'denied',
  unresolved: 'unverifiable',
};

/**
 * The one batched artifact check per shared view (SS0), the artifact
 * counterpart of `SharedCitationService`: a stream subscription or a
 * conversation read asks once for the artifacts it shows, with the viewer's
 * own credential. Fails closed: when the check cannot be made every artifact
 * is hidden and the failure is logged. Log lines carry counts, never an
 * artifact id or name.
 */
export class SharedArtifactService {
  constructor(
    private readonly artifacts: ArtifactReadAccess | null,
    private readonly logger: HarnessLogger = silentHarnessLogger,
  ) {}

  async decide(
    viewer: CitationViewer,
    artifactIds: Iterable<string>,
    unavailable: CheckUnavailable = () => undefined,
  ): Promise<ArtifactAccess> {
    const distinct = [...new Set(artifactIds)];
    if (distinct.length === 0) return ArtifactAccess.hideAll();
    const started = performance.now();
    const fields = {
      orgId: viewer.orgId,
      sessionId: viewer.sessionId,
      runId: viewer.runId,
      requestId: viewer.requestId,
      surface: viewer.surface,
      artifacts: distinct.length,
    };
    const fail = (reason: string): ArtifactAccess => {
      this.logger.warn(
        'artifacts.access_check_failed',
        harnessLogMeta('artifacts.access_check_failed', {
          ...fields,
          reason,
          ms: elapsedMs(started),
          choice: 'hide_artifacts',
        }),
      );
      unavailable(reason);
      return ArtifactAccess.hiding(distinct);
    };
    if (this.artifacts === null) return fail('not_configured');
    if (viewer.authorization === undefined || viewer.authorization === '') {
      return fail('no_credential');
    }
    let decisions: ReadonlyMap<string, ArtifactDecision>;
    try {
      decisions = await this.artifacts.decide({
        authorization: viewer.authorization,
        artifactIds: distinct,
        ...(viewer.timeoutMs !== undefined && { timeoutMs: viewer.timeoutMs }),
      });
    } catch (error) {
      return fail(
        error instanceof RecordAccessUnavailableError
          ? error.reason
          : 'unavailable',
      );
    }
    const tally: Tally = { allowed: 0, denied: 0, unverifiable: 0 };
    const open = new Map<string, OpenVersions>();
    for (const artifactId of distinct) {
      const { status, openVersions } = decisions.get(artifactId) ?? {
        status: 'denied' as const,
      };
      tally[TALLY_OF[status]] += 1;
      open.set(
        artifactId,
        status === 'readable' ? (openVersions ?? 'every') : [],
      );
    }
    this.logger.info(
      'artifacts.access_checked',
      harnessLogMeta('artifacts.access_checked', {
        ...fields,
        ...tally,
        ms: elapsedMs(started),
      }),
    );
    return ArtifactAccess.of(open);
  }

  /** Conversation messages as a reader who does not own them may see their artifacts. */
  async messagesFor<T>(viewer: CitationViewer, messages: T): Promise<T> {
    const access = await this.decide(viewer, messageArtifactIds(messages));
    return access.messages(messages);
  }
}
