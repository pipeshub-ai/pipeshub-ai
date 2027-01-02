/**
 * A dashboard an agent suggested to the person who asked. It is theirs alone. In the journal it is an event of its own,
 * live a CUSTOM frame of its own name, and stored a part of its own type on the answer's row. The calls that made it hold
 * the same words in their arguments. Whoever hands a run, a row or a history to somebody else goes by this file.
 */

/** The journal's event: `{ proposalId, definition, dashboardId?, baseVersion? }`. */
export const DASHBOARD_PROPOSED = 'x.pipeshub.dashboard.proposed';

/** The stored part (Python `actions/dashboards/tools.py` `PROPOSAL_PART`). */
export const DASHBOARD_PROPOSAL_PART = 'dashboard_proposal';

/**
 * The names a call of a tool whose arguments hold a whole definition may bear (Python `TOOL_IDS`): the tool's, one the
 * model wrote twice over, or the toolset's (`TOOLSET`).
 */
const DASHBOARD_TOOL = /^dashboards(__|$)/;

/**
 * Whether this step called one of them. `call_tool` runs the tool its arguments name, and its step bears that tool's own
 * name only once the worker has presented the call: until then the arguments say it, and unreadable ones count as theirs.
 */
export const callsDashboardTool = (step: {
  toolName?: unknown;
  args?: unknown;
}): boolean => {
  const { toolName, args } = step;
  if (toolName !== 'call_tool') return DASHBOARD_TOOL.test(String(toolName));
  try {
    const called = (typeof args === 'string' ? JSON.parse(args) : args) as {
      name?: unknown;
      arguments?: unknown;
    } | null;
    return callsDashboardTool({
      toolName: called?.name,
      args: called?.arguments,
    });
  } catch {
    return true;
  }
};

/** A suggested dashboard, as its asker is given it. */
export interface DashboardProposal {
  proposalId: string;
  definition: Record<string, unknown>;
  /** The dashboard it changes and the version it was made from; both or neither. */
  dashboardId?: string;
  baseVersion?: number;
}

/**
 * The suggestion a frame, an event or a stored part holds, and no other field of it. Undefined for anything else, and
 * for one whose definition went with a record it was made from.
 */
export const proposalIn = (value: unknown): DashboardProposal | undefined => {
  const { proposalId, definition, dashboardId, baseVersion } = (value ??
    {}) as Record<string, unknown>;
  if (
    typeof proposalId !== 'string' ||
    proposalId === '' ||
    (definition as { schemaVersion?: unknown } | null | undefined)
      ?.schemaVersion === undefined
  )
    return undefined;
  return {
    proposalId,
    definition: definition as Record<string, unknown>,
    ...(typeof dashboardId === 'string' &&
      typeof baseVersion === 'number' && { dashboardId, baseVersion }),
  };
};

/**
 * Whether stored parts hold a suggested dashboard or a call that made one, a sub-agent's own parts included. The answer's
 * text may then tell what no list of sources stands for: a title, a total, that nothing was found. So such an answer is its
 * asker's until they share it, whatever its label and its lists say.
 */
export const holdsDashboard = (parts: unknown): boolean =>
  Array.isArray(parts) &&
  parts.some((entry: unknown) => {
    const part = entry as {
      type?: unknown;
      toolName?: unknown;
      args?: unknown;
      parts?: unknown;
    } | null;
    return (
      part?.type === DASHBOARD_PROPOSAL_PART ||
      callsDashboardTool(part ?? {}) ||
      holdsDashboard(part?.parts)
    );
  });
