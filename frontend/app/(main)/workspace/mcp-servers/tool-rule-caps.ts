import type { McpMyServerEntry, McpToolRule } from './types';

/** Rules over a person's own for a server's tools, which theirs can only make stricter. */
export interface McpToolRuleCaps {
  /** True while the caps are not known yet: the editor shows no rules and refuses to save. */
  loading: boolean;
  /** Shown instead of the rules, and the editor refuses to save: the person's rules are never offered or saved
   * without their caps. */
  error: string | null;
  /** Kept referentially stable between renders: the editor's rows and pending changes are memoised on it. */
  rules: Record<string, McpToolRule>;
  /** A capped row's caption, worded by whoever supplies the caps. */
  describe: (rule: McpToolRule) => string;
  /** A line above the list. */
  note?: string;
}

/** The caps on a server's tools (OSS: none). Called on every render; `instance` is null where no editor of the
 * person's own is shown. Null only when the server has no caps: while they are not known return `loading: true`,
 * and after a failed read return `error`, never null. A null in those states would let a save drop the person's
 * own rule for a capped tool (one equal to the tool's starting rule), and the cap would then decide alone. */
export function useMcpToolRuleCaps(_instance: McpMyServerEntry | null): McpToolRuleCaps | null {
  return null;
}
