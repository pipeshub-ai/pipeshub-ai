/** Non-fatal stream event: the run went on without these tools. */
export const TOOLS_UNAVAILABLE_EVENT = 'tools_unavailable';

export type UnavailableToolKind = 'toolset' | 'mcp';
export type UnavailableToolProblem = 'not_configured' | 'not_authenticated' | 'not_found';
export type UnavailableToolScope = 'org' | 'personal' | 'unknown';

/** A toolset or MCP server the person asking could not use on this run. */
export interface UnavailableTool {
  kind: UnavailableToolKind;
  instanceId: string;
  displayName: string;
  name?: string;
  problem: UnavailableToolProblem;
  /** MCP: none | api_token | oauth | headers. Usually absent for toolsets. */
  authMode?: string;
  /** One credential for everyone, which only an administrator can enter. */
  sharedCredential: boolean;
  /** The person asking can connect it themselves. */
  userCanConnect: boolean;
  /**
   * An action's instance: the organization's, or one person's own (`personal`), which only that person can connect.
   * `unknown`: its owner could not be read, so it is neither connectable here nor an admin's to set up.
   */
  scope?: UnavailableToolScope;
  /** The answer called the tool's stub, so it needed the tool. A list saved before that named every tool left out. */
  needed?: boolean;
}

export interface ToolsUnavailableNotice {
  agentId?: string;
  serviceAccount: boolean;
  items: UnavailableTool[];
}

const KINDS: ReadonlySet<string> = new Set<UnavailableToolKind>(['toolset', 'mcp']);
const PROBLEMS: ReadonlySet<string> = new Set<UnavailableToolProblem>(['not_configured', 'not_authenticated', 'not_found']);
const MAX_ITEMS = 50;

function nonEmpty(value: unknown): string | undefined {
  return typeof value === 'string' && value.trim() ? value : undefined;
}

export function parseUnavailableTool(raw: unknown): UnavailableTool | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  const instanceId = nonEmpty(r.instanceId);
  if (!instanceId || typeof r.kind !== 'string' || !KINDS.has(r.kind)) return null;
  if (typeof r.problem !== 'string' || !PROBLEMS.has(r.problem)) return null;
  const name = nonEmpty(r.name);
  const authMode = nonEmpty(r.authMode);
  return {
    kind: r.kind as UnavailableToolKind,
    instanceId,
    displayName: nonEmpty(r.displayName) ?? name ?? instanceId,
    ...(name ? { name } : {}),
    problem: r.problem as UnavailableToolProblem,
    ...(authMode ? { authMode } : {}),
    sharedCredential: r.sharedCredential === true,
    userCanConnect: r.userCanConnect === true,
    ...(r.scope === 'org' || r.scope === 'personal' || r.scope === 'unknown' ? { scope: r.scope } : {}),
    ...(r.needed === true ? { needed: true } : {}),
  };
}

/** The well-formed items of `raw`; anything else is dropped. */
export function parseUnavailableTools(raw: unknown): UnavailableTool[] {
  if (!Array.isArray(raw)) return [];
  const items: UnavailableTool[] = [];
  const seen = new Set<string>();
  for (const entry of raw.slice(0, MAX_ITEMS)) {
    const item = parseUnavailableTool(entry);
    if (!item || seen.has(`${item.kind}:${item.instanceId}`)) continue;
    seen.add(`${item.kind}:${item.instanceId}`);
    items.push(item);
  }
  return items;
}

/** The `tools_unavailable` event's value, or null when it lists nothing usable. */
export function toolsUnavailableNotice(value: unknown): ToolsUnavailableNotice | null {
  if (!value || typeof value !== 'object') return null;
  const v = value as Record<string, unknown>;
  const items = parseUnavailableTools(v.items);
  if (items.length === 0) return null;
  return {
    agentId: nonEmpty(v.agentId),
    serviceAccount: v.serviceAccount === true,
    items,
  };
}

/** Another person's own action: only they can connect it, so neither the person asking nor an admin can. */
export function someoneElsesPersonalAction(item: UnavailableTool): boolean {
  return item.kind === 'toolset' && item.scope === 'personal' && !item.userCanConnect;
}

/** An action whose owner could not be read: it may be someone else's, so nobody here (nor an admin) is named. */
export function ownerUnchecked(item: UnavailableTool): boolean {
  return item.kind === 'toolset' && item.scope === 'unknown' && !item.userCanConnect;
}

/** Whether the person in the chat can connect this item here. */
export function connectableHere(item: UnavailableTool, serviceAccount: boolean): boolean {
  if (serviceAccount || !item.userCanConnect || item.sharedCredential || item.problem === 'not_found') return false;
  if (item.kind === 'toolset') return true;
  return item.authMode === 'oauth' || item.authMode === 'api_token' || item.authMode === 'headers';
}
