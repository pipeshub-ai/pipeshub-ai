/**
 * Scopes ticked when the new-token form opens: the ones that only read, from the stock
 * MCP scope set. Search needs `semantic:write` (the route it calls requires it), so it
 * counts as reading. A fixed list, because the form now offers every scope the caller's
 * role allows: other reads (some admin-only) and scopes that change data, run agents or
 * chat (chat can run connected actions) are left for the person to tick.
 */
const DEFAULT_TICKED = new Set([
  'openid',
  'profile',
  'email',
  'semantic:read',
  'semantic:write',
  'kb:read',
  'team:read',
  'user:read',
  'usergroup:read',
  'config:read',
  'agent:read',
  'connector:read',
  'code:read',
  'project:read',
]);

export function defaultPatScopes(names: readonly string[]): Set<string> {
  return new Set(names.filter((name) => DEFAULT_TICKED.has(name)));
}
