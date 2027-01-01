export const OAuthScopeNames = Object.freeze({
  // Organization Management
  ORG_READ: 'org:read',
  ORG_WRITE: 'org:write',
  ORG_ADMIN: 'org:admin',

  // User Management
  USER_READ: 'user:read',
  USER_WRITE: 'user:write',
  USER_INVITE: 'user:invite',
  USER_DELETE: 'user:delete',

  // User Groups
  USERGROUP_READ: 'usergroup:read',
  USERGROUP_WRITE: 'usergroup:write',

  // Teams
  TEAM_READ: 'team:read',
  TEAM_WRITE: 'team:write',

  // Knowledge Base
  KB_READ: 'kb:read',
  KB_WRITE: 'kb:write',
  KB_DELETE: 'kb:delete',
  KB_UPLOAD: 'kb:upload',

  // Semantic Search
  SEMANTIC_READ: 'semantic:read',
  SEMANTIC_WRITE: 'semantic:write',
  SEMANTIC_DELETE: 'semantic:delete',

  // Conversations
  CONVERSATION_READ: 'conversation:read',
  CONVERSATION_WRITE: 'conversation:write',
  CONVERSATION_CHAT: 'conversation:chat',

  // Agents
  AGENT_READ: 'agent:read',
  AGENT_WRITE: 'agent:write',
  AGENT_EXECUTE: 'agent:execute',

  // Agent Skills
  SKILL_READ: 'skill:read',
  SKILL_WRITE: 'skill:write',

  // Prompt Library
  PROMPT_READ: 'prompt:read',
  PROMPT_WRITE: 'prompt:write',

  // Dashboards
  DASHBOARD_READ: 'dashboard:read',

  // MCP Servers
  MCP_READ: 'mcp:read',
  MCP_WRITE: 'mcp:write',
  MCP_DELETE: 'mcp:delete',

  // Toolsets
  TOOLSET_READ: 'toolset:read',
  TOOLSET_WRITE: 'toolset:write',
  TOOLSET_DELETE: 'toolset:delete',

  // Notifications
  NOTIFICATION_READ: 'notification:read',
  NOTIFICATION_WRITE: 'notification:write',

  // Projects
  PROJECT_READ: 'project:read',
  PROJECT_WRITE: 'project:write',
  PROJECT_DELETE: 'project:delete',

  // Connectors
  CONNECTOR_READ: 'connector:read',
  CONNECTOR_WRITE: 'connector:write',
  CONNECTOR_SYNC: 'connector:sync',
  CONNECTOR_DELETE: 'connector:delete',

  // Code graph
  CODE_READ: 'code:read',
  CODE_WRITE: 'code:write',

  // Data explorer
  DATA_EXPLORER_READ: 'data_explorer:read',

  // Configuration
  CONFIG_READ: 'config:read',
  CONFIG_WRITE: 'config:write',

  // Crawling
  CRAWL_READ: 'crawl:read',
  CRAWL_WRITE: 'crawl:write',
  CRAWL_DELETE: 'crawl:delete',

  // OpenID Connect / Identity
  OPENID: 'openid',
  PROFILE: 'profile',
  EMAIL: 'email',
  OFFLINE_ACCESS: 'offline_access',
} as const);

export type OAuthScopeNames =
  (typeof OAuthScopeNames)[keyof typeof OAuthScopeNames];
