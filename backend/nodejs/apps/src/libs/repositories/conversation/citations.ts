/**
 * When a citation may go. Messages name citations by id, and one id can be named by several sessions: a Compare branch
 * copies its parent's rows, and forks made before forks copied their citations share the source's. So a citation goes
 * only once no message of the organisation names it.
 */
export async function unusedCitationIds(
  ids: string[],
  inUse: (ids: string[]) => Promise<string[]>,
): Promise<string[]> {
  const wanted = [...new Set(ids)];
  if (wanted.length === 0) return [];
  const used = new Set(await inUse(wanted));
  return wanted.filter((id) => !used.has(id));
}
