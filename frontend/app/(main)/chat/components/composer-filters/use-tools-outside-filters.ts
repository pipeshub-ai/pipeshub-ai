import { useToolCatalog } from '@/chat/hooks/use-project-scope-hydration';
import { bareToolFullName } from '@/chat/tool-groups';
import { projectCapabilitiesKey, useChatStore } from '@/chat/store';
import { selectActionsEnabled, selectMcpEnabled, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';

/**
 * Whether the next question can use a connected app or an MCP server, which the composer's filters don't limit. An
 * agent and a project name theirs; the assistant's come from the same catalog its tools panel reads.
 */
export function useToolsOutsideFilters(agentKey?: string | null): boolean {
  const actionsOn = useFeatureFlagsStore(selectActionsEnabled);
  const mcpOn = useFeatureFlagsStore(selectMcpEnabled);
  const projectScope = useChatStore((s) => (agentKey ? null : s.projectScope));
  const capsKey = agentKey || (projectScope ? projectCapabilitiesKey(projectScope.projectId) : null);
  // The turn uses tools only for an agent or in agent mode, and only while Actions is on for it.
  const usesTools = useChatStore(
    (s) =>
      (Boolean(agentKey) || s.settings.queryMode === 'agent') &&
      ((capsKey ? s.scopedAgentCapabilities[capsKey] : s.settings.agentCapabilities)?.actions ?? true),
  );
  const agentApps = useChatStore((s) => s.agentChatToolGroups);
  const agentMcp = useChatStore((s) => s.agentChatMcpGroups);
  // The tools left on for the next question; null when none was taken off.
  const picked = useChatStore((s) =>
    agentKey ? s.agentStreamTools : s.projectScope ? s.projectStreamTools : s.universalAgentStreamTools,
  );
  const { data } = useToolCatalog(mcpOn, usesTools && !agentKey && !projectScope && (actionsOn || mcpOn), true);

  if (!usesTools) return false;
  const left = picked && new Set(picked.map(bareToolFullName));
  const anyOn = (groups: ReadonlyArray<{ fullNames: string[] }> = []) =>
    groups.some((g) => !left || g.fullNames.some((name) => left.has(bareToolFullName(name))));
  const [apps, mcp] = agentKey
    ? [agentApps.filter((g) => g.toolsetSlug !== 'web_search'), agentMcp]
    : [(projectScope ?? data)?.toolGroups, (projectScope ?? data)?.mcpGroups];
  return (actionsOn && anyOn(apps)) || (mcpOn && anyOn(mcp));
}
