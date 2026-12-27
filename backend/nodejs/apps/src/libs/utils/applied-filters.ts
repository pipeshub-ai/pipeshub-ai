/**
 * `appliedFilters` as a person other than the message's sender may see them: without `people`, which hold
 * the ids and the names the asker chose. The rest carries no one's identity and stays. One rule
 * for what a viewer is shown and what a fork copies. `actor` is who sent the message (the conversation's
 * owner when it names no sender); `viewerId` is who is shown or keeps the copy.
 */
export const appliedFiltersFor = <F extends object>(
  filters: F,
  actor: string,
  viewerId: string,
): F => {
  if (actor === viewerId || !('people' in filters)) return filters;
  const { people: _people, ...rest } = filters as Record<string, unknown>;
  return rest as F;
};

const isPlain = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

/** The filter lists a question saved before `mentioned` was stored keeps: its folders and records, as its chat shows them. */
const NAMED_BEFORE_THE_FLAG = new Set([
  'recordGroups',
  'records',
  'recordsExact',
]);

/**
 * A question's filters with only the sources its asker named with @ (`mentioned`). In an agent's chat every other entry
 * is the agent's own knowledge: its chat can only narrow the agent's sources, and the run never searches past them. A
 * question saved before `mentioned` was stored, where no node says either way, keeps its folders and records (what its
 * chat shows as named, `mentionedNodes`) and drops its apps and collections.
 */
export const namedByAsker = (filters: unknown): unknown => {
  if (!isPlain(filters)) return filters;
  const flagged = Object.values(filters).some(
    (nodes) =>
      Array.isArray(nodes) &&
      nodes.some(
        (node) => isPlain(node) && typeof node.mentioned === 'boolean',
      ),
  );
  return Object.fromEntries(
    Object.entries(filters).map(([key, nodes]) => [
      key,
      Array.isArray(nodes)
        ? nodes.filter(
            (node) =>
              isPlain(node) &&
              (flagged
                ? node.mentioned === true
                : NAMED_BEFORE_THE_FLAG.has(key)),
          )
        : nodes,
    ]),
  );
};
