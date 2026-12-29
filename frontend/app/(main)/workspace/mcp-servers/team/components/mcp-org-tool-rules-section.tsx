import type { ComponentType } from 'react';
import type { McpRuleTool } from '../../tool-rules';

export interface McpOrgToolRulesSectionProps {
  instanceId: string;
  /** The server's tools; null while they aren't known. */
  tools: McpRuleTool[] | null;
}

/** An organization server's rules for its tools, on its tools tab, or null (OSS: none; the tab shows its own). */
export const McpOrgToolRulesSection: ComponentType<McpOrgToolRulesSectionProps> | null = null;
