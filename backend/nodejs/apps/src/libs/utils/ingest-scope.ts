/** The one scope of a client that pushes content to a custom source. It opens nothing else. */
export const CONNECTOR_INGEST_SCOPE = 'connector:ingest';

/** Whether a token's `scope` claim holds the push scope. */
export function carriesIngestScope(scope: unknown): boolean {
  return (
    typeof scope === 'string' &&
    scope.split(/\s+/).includes(CONNECTOR_INGEST_SCOPE)
  );
}

export const INGEST_SCOPE_REFUSAL_MESSAGE =
  'This token can only push content to its custom source';
