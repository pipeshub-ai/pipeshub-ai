/**
 * What the route inventory build does for this build's own routes, beyond the
 * shared steps in generate.ts, before `Application.configureRoutes` runs.
 * Only scripts/route-inventory imports this file; the server never does.
 */
/**
 * Modes a build cannot serve together, each with the environment that selects it. The inventory is built once per
 * mode and lists each route with the modes that serve it. None here: one build serves every route.
 */
export const BUILD_MODES: readonly { name: string; env: Record<string, string> }[] = [];

export async function prepareRoutesOfThisBuild(
  _stub: (name: string) => unknown,
): Promise<void> {
  // Nothing: every route this build mounts is built from stub containers alone.
}
