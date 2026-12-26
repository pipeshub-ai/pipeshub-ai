import type { SourceStatus } from './record-access';

export interface ArtifactReadQuery {
  /** The viewer's own bearer credential; the authority resolves whose access is checked from it. */
  authorization: string;
  artifactIds: readonly string[];
  /** How long the check may take, at most, in one try; the authority's own budget when not given. */
  timeoutMs?: number;
}

/** One artifact's answer: `openVersions` names the versions the viewer may see, when it is not every one. */
export interface ArtifactDecision {
  status: SourceStatus;
  openVersions?: readonly number[];
}

/**
 * Which artifacts of a conversation a reader who does not own it may see now
 * (SS0). `readable` while the provenance of one of its versions is known and
 * every source in it is readable by the viewer (`openVersions`); `unresolved`
 * when its provenance is unknown. Rejects with `RecordAccessUnavailableError` when it cannot decide,
 * so callers fail closed.
 */
export interface ArtifactReadAccess {
  decide(
    query: ArtifactReadQuery,
  ): Promise<ReadonlyMap<string, ArtifactDecision>>;
}
