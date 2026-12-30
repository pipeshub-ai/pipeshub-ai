/* eslint-disable @typescript-eslint/require-await -- This deterministic adapter implements the asynchronous port without I/O. */
import {
  ArtifactDecision,
  ArtifactReadAccess,
  ArtifactReadQuery,
} from '../ports/artifact-access';
import {
  RecordAccessFailure,
  RecordAccessUnavailableError,
} from '../ports/record-access';

/**
 * Readable artifacts per credential; every other artifact is `unresolved`
 * (provenance unknown), as the production authority answers today.
 * `queries` records every call, `failWith` makes the next ones reject,
 * `dropAnswers` answers for nothing.
 */
export class InMemoryArtifactReadAccess implements ArtifactReadAccess {
  readonly queries: ArtifactReadQuery[] = [];
  failWith: RecordAccessFailure | null = null;
  dropAnswers = false;
  private readonly readable = new Map<string, Set<string>>();
  private readonly denied = new Set<string>();
  /** By credential, as `readable`. */
  private readonly open = new Map<string, Map<string, readonly number[]>>();

  grant(authorization: string, ...artifactIds: string[]): this {
    const granted = this.readable.get(authorization) ?? new Set<string>();
    for (const id of artifactIds) granted.add(id);
    this.readable.set(authorization, granted);
    return this;
  }

  /** `grant`, of these versions only. */
  grantVersions(
    authorization: string,
    artifactId: string,
    versions: readonly number[],
  ): this {
    const opened =
      this.open.get(authorization) ?? new Map<string, readonly number[]>();
    this.open.set(authorization, opened.set(artifactId, versions));
    return this.grant(authorization, artifactId);
  }

  /** Provenance known, and some source in it unreadable for everyone. */
  deny(...artifactIds: string[]): this {
    for (const id of artifactIds) this.denied.add(id);
    return this;
  }

  async decide(
    query: ArtifactReadQuery,
  ): Promise<ReadonlyMap<string, ArtifactDecision>> {
    this.queries.push({
      authorization: query.authorization,
      artifactIds: [...query.artifactIds],
    });
    if (this.failWith !== null) {
      throw new RecordAccessUnavailableError(this.failWith, 'injected failure');
    }
    const decided = new Map<string, ArtifactDecision>();
    if (this.dropAnswers) return decided;
    const granted = this.readable.get(query.authorization) ?? new Set<string>();
    for (const id of query.artifactIds) {
      const openVersions = this.open.get(query.authorization)?.get(id);
      decided.set(
        id,
        granted.has(id)
          ? {
              status: 'readable',
              ...(openVersions !== undefined && { openVersions }),
            }
          : { status: this.denied.has(id) ? 'denied' : 'unresolved' },
      );
    }
    return decided;
  }
}
