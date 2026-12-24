import { useToolCatalog } from '@/chat/hooks/use-project-scope-hydration';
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
  const agentHasApps = useChatStore((s) => s.agentChatToolGroups.some((g) => g.toolsetSlug !== 'web_search'));
  const agentHasMcp = useChatStore((s) => s.agentChatMcpGroups.length > 0);
  const { data } = useToolCatalog(mcpOn, usesTools && !agentKey && !projectScope && (actionsOn || mcpOn), true);

  if (!usesTools) return false;
  const [apps, mcp] = agentKey
    ? [agentHasApps, agentHasMcp]
    : [(projectScope ?? data)?.toolGroups.length, (projectScope ?? data)?.mcpGroups.length];
  return Boolean((actionsOn && apps) || (mcpOn && mcp));
}
