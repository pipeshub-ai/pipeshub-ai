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
