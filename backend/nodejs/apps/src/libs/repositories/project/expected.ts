import { isDeepStrictEqual } from 'util';
import { ConflictError } from '../../errors/http.errors';
import type { ProjectDto, ProjectPatch } from './types';

export const projectChangedError = (): ConflictError =>
  new ConflictError(
    'The project was changed while you were saving. Reload it and try again.',
  );

/** Refuses a write when a field in `expected` no longer holds what the caller read. */
export function assertExpected(
  current: ProjectDto,
  expected: ProjectPatch,
): void {
  for (const key of Object.keys(expected) as Array<keyof ProjectPatch>) {
    if (!isDeepStrictEqual(current[key], expected[key]))
      throw projectChangedError();
  }
}

/** Whether two reads of a project share its files with the same people, in the same roles. */
export function sameSharing(a: ProjectDto, b: ProjectDto): boolean {
  const of = (p: ProjectDto): string =>
    JSON.stringify([
      p.userId,
      p.visibility,
      p.members
        .map((m) => `${m.principalType}:${m.principalId}:${m.role}`)
        .sort(),
    ]);
  return of(a) === of(b);
}
