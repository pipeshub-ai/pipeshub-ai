/**
 * What the route inventory build does for this build's own routes, beyond the
 * shared steps in generate.ts, before `Application.configureRoutes` runs.
 * Only scripts/route-inventory imports this file; the server never does.
 */
export async function prepareRoutesOfThisBuild(
  _stub: (name: string) => unknown,
): Promise<void> {
  // Nothing: every route this build mounts is built from stub containers alone.
}
