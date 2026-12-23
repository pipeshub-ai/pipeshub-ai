/** Per project: how many times this tab wrote the cached detail itself (a save, a delete, a leave). */
const detailWrites = new Map<string, number>();

export const detailWritesOf = (projectId: string): number => detailWrites.get(projectId) ?? 0;

/** Call before writing the cached detail with what this tab knows is newer than any read still out. */
export function noteDetailWrite(projectId: string): void {
  detailWrites.set(projectId, detailWritesOf(projectId) + 1);
}
