'use client';

import type { AgentChatUnusableMcpServer } from '@/app/(main)/agents/api';

export interface AgentMcpTabNoticeProps {
  /** The agent's MCP servers this chat leaves out. */
  servers: AgentChatUnusableMcpServer[];
}

/** Every attached server is usable here, so there is nothing to explain. */
export function AgentMcpTabNotice(_props: AgentMcpTabNoticeProps) {
  return null;
}
