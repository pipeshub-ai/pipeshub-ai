export interface ScopeDefinition {
  name: string;
  description: string;
  category: string;
  requiresUserConsent: boolean;
}

export const OAuthScopes: Record<string, ScopeDefinition> = {
  // Organization Management
  'org:read': {
    name: 'org:read',
    description: 'Read organization information',
    category: 'Organization',
    requiresUserConsent: true,
  },
  'org:write': {
    name: 'org:write',
    description: 'Update organization settings',
    category: 'Organization',
    requiresUserConsent: true,
  },
  'org:admin': {
    name: 'org:admin',
    description: 'Full organization administration',
    category: 'Organization',
    requiresUserConsent: true,
  },

  // User Management
  'user:read': {
    name: 'user:read',
    description: 'Read user profiles',
    category: 'Users',
    requiresUserConsent: true,
  },
  'user:write': {
    name: 'user:write',
    description: 'Update user profiles',
    category: 'Users',
    requiresUserConsent: true,
  },
  'user:invite': {
    name: 'user:invite',
    description: 'Invite new users to organization',
    category: 'Users',
    requiresUserConsent: true,
  },
  'user:delete': {
    name: 'user:delete',
    description: 'Delete users from organization',
    category: 'Users',
    requiresUserConsent: true,
  },

  // User Groups
  'usergroup:read': {
    name: 'usergroup:read',
    description: 'Read user groups',
    category: 'User Groups',
    requiresUserConsent: true,
  },
  'usergroup:write': {
    name: 'usergroup:write',
    description: 'Create and manage user groups',
    category: 'User Groups',
    requiresUserConsent: true,
  },

  // Teams
  'team:read': {
    name: 'team:read',
    description: 'Read team information',
    category: 'Teams',
    requiresUserConsent: true,
  },
  'team:write': {
    name: 'team:write',
    description: 'Create and manage teams',
    category: 'Teams',
    requiresUserConsent: true,
  },

  // Knowledge Base
  'kb:read': {
    name: 'kb:read',
    description: 'Read knowledge bases and records',
    category: 'Knowledge Base',
    requiresUserConsent: true,
  },
  'kb:write': {
    name: 'kb:write',
    description: 'Create and update knowledge bases',
    category: 'Knowledge Base',
    requiresUserConsent: true,
  },
  'kb:delete': {
    name: 'kb:delete',
    description: 'Delete knowledge bases and records',
    category: 'Knowledge Base',
    requiresUserConsent: true,
  },
  'kb:upload': {
    name: 'kb:upload',
    description: 'Upload files to knowledge bases',
    category: 'Knowledge Base',
    requiresUserConsent: true,
  },

  // Semantic Search
  'semantic:read': {
    name: 'semantic:read',
    description: 'Read semantic search results and history',
    category: 'Semantic',
    requiresUserConsent: true,
  },
  'semantic:write': {
    name: 'semantic:write',
    description: 'Execute semantic search queries',
    category: 'Semantic',
    requiresUserConsent: true,
  },
  'semantic:delete': {
    name: 'semantic:delete',
    description: 'Delete semantic search history',
    category: 'Semantic',
    requiresUserConsent: true,
  },

  // Conversations
  'conversation:read': {
    name: 'conversation:read',
    description: 'Read conversations',
    category: 'Conversations',
    requiresUserConsent: true,
  },
  'conversation:write': {
    name: 'conversation:write',
    description: 'Create and manage conversations',
    category: 'Conversations',
    requiresUserConsent: true,
  },
  'conversation:chat': {
    name: 'conversation:chat',
    description: 'Send messages in conversations',
    category: 'Conversations',
    requiresUserConsent: true,
  },

  // Agents
  'agent:read': {
    name: 'agent:read',
    description: 'Read AI agents',
    category: 'Agents',
    requiresUserConsent: true,
  },
  'agent:write': {
    name: 'agent:write',
    description: 'Create and manage AI agents',
    category: 'Agents',
    requiresUserConsent: true,
  },
  'agent:execute': {
    name: 'agent:execute',
    description: 'Execute AI agents',
    category: 'Agents',
    requiresUserConsent: true,
  },

  // Agent Skills
  'skill:read': {
    name: 'skill:read',
    description: 'Read custom agent skills',
    category: 'Agents',
    requiresUserConsent: true,
  },
  'skill:write': {
    name: 'skill:write',
    description: 'Create and manage custom agent skills',
    category: 'Agents',
    requiresUserConsent: true,
  },

  // Prompt Library
  'prompt:read': {
    name: 'prompt:read',
    description: 'Read saved and published prompts',
    category: 'Prompt Library',
    requiresUserConsent: true,
  },
  'prompt:write': {
    name: 'prompt:write',
    description: 'Create and manage saved prompts',
    category: 'Prompt Library',
    requiresUserConsent: true,
  },

  // Notifications
  'notification:read': {
    name: 'notification:read',
    description: 'Read your notifications',
    category: 'Notifications',
    requiresUserConsent: true,
  },
  'notification:write': {
    name: 'notification:write',
    description: 'Mark your notifications as read, archive and remove them',
    category: 'Notifications',
    requiresUserConsent: true,
  },

  // MCP Servers
  'mcp:read': {
    name: 'mcp:read',
    description: 'Read MCP servers and their tools',
    category: 'MCP Servers',
    requiresUserConsent: true,
  },
  'mcp:write': {
    name: 'mcp:write',
    description: 'Add, configure and authenticate MCP servers',
    category: 'MCP Servers',
    requiresUserConsent: true,
  },
  'mcp:delete': {
    name: 'mcp:delete',
    description: 'Remove MCP servers and their credentials',
    category: 'MCP Servers',
    requiresUserConsent: true,
  },

  // Toolsets
  'toolset:read': {
    name: 'toolset:read',
    description: 'Read toolsets and their authentication status',
    category: 'Toolsets',
    requiresUserConsent: true,
  },
  'toolset:write': {
    name: 'toolset:write',
    description: 'Add, configure and authenticate toolsets',
    category: 'Toolsets',
    requiresUserConsent: true,
  },
  'toolset:delete': {
    name: 'toolset:delete',
    description: 'Remove toolsets and their credentials',
    category: 'Toolsets',
    requiresUserConsent: true,
  },

  // Projects
  'project:read': {
    name: 'project:read',
    description: 'Read projects and their conversations',
    category: 'Projects',
    requiresUserConsent: true,
  },
  'project:write': {
    name: 'project:write',
    description:
      'Create, update and share projects. Adding files to a project also needs kb:write',
    category: 'Projects',
    requiresUserConsent: true,
  },
  'project:delete': {
    name: 'project:delete',
    description: 'Delete projects',
    category: 'Projects',
    requiresUserConsent: true,
  },

  // Connectors
  'connector:read': {
    name: 'connector:read',
    description: 'Read connector configurations',
    category: 'Connectors',
    requiresUserConsent: true,
  },
  'connector:write': {
    name: 'connector:write',
    description: 'Create and update connectors',
    category: 'Connectors',
    requiresUserConsent: true,
  },
  'connector:sync': {
    name: 'connector:sync',
    description: 'Trigger connector synchronization',
    category: 'Connectors',
    requiresUserConsent: true,
  },
  'connector:delete': {
    name: 'connector:delete',
    description: 'Delete connectors',
    category: 'Connectors',
    requiresUserConsent: true,
  },

  // Code graph
  'code:read': {
    name: 'code:read',
    description: 'Read indexed code repositories and their code graph',
    category: 'Code',
    requiresUserConsent: true,
  },
  'code:write': {
    name: 'code:write',
    description: 'Push local repositories to be indexed into the code graph',
    category: 'Code',
    requiresUserConsent: true,
  },

  // Data explorer (Admin only): read the org's raw stored data, once the operator turned it on
  'data_explorer:read': {
    name: 'data_explorer:read',
    description: "Read the organization's raw stored data in the data explorer",
    category: 'Configuration',
    requiresUserConsent: true,
  },

  // Configuration (Admin only)
  'config:read': {
    name: 'config:read',
    description: 'Read system configuration',
    category: 'Configuration',
    requiresUserConsent: true,
  },

  // Crawling Manager
  'crawl:read': {
    name: 'crawl:read',
    description: 'Read crawling jobs',
    category: 'Crawling',
    requiresUserConsent: true,
  },
  'crawl:write': {
    name: 'crawl:write',
    description: 'Create and manage crawling jobs',
    category: 'Crawling',
    requiresUserConsent: true,
  },
  'crawl:delete': {
    name: 'crawl:delete',
    description: 'Delete crawling jobs',
    category: 'Crawling',
    requiresUserConsent: true,
  },

  // OpenID Connect standard scopes
  openid: {
    name: 'openid',
    description: 'OpenID Connect authentication',
    category: 'Identity',
    requiresUserConsent: false,
  },
  profile: {
    name: 'profile',
    description: 'User profile information (name, picture)',
    category: 'Identity',
    requiresUserConsent: true,
  },
  email: {
    name: 'email',
    description: 'User email address',
    category: 'Identity',
    requiresUserConsent: true,
  },

  // Offline access
  offline_access: {
    name: 'offline_access',
    description: 'Access when user is offline (refresh tokens)',
    category: 'Access',
    requiresUserConsent: true,
  },
};

/**
 * Scopes no token may hold any more. Organization configuration changes only from an
 * interactive session, so `config:write` is not offered, a request for it is refused,
 * and a token issued before the change loses it when it is used.
 */
export const RetiredTokenScopes: ReadonlySet<string> = new Set([
  'config:write',
]);

export const RETIRED_SCOPE_MESSAGE =
  "config:write can't be granted to tokens; change configuration in the PipesHub UI";

/** `scopes` without the retired ones. */
export function withoutRetiredScopes(scopes: readonly string[]): string[] {
  return scopes.filter((scope) => !RetiredTokenScopes.has(scope));
}

/**
 * Scopes non–org-admin users cannot register on OAuth apps (org admins get all scopes).
 * `code:write` is not one: a pushed repository is indexed only into the pusher's own
 * personal connector, and the device login app every user signs in with is cut to the
 * scopes a member may hold.
 */
export const AdminOnlyScopes = new Set<string>([
  'org:write',
  'org:admin',
  'user:invite',
  'user:delete',
  'usergroup:write',
  'team:write',
  'crawl:write',
  'crawl:delete',
  'data_explorer:read',
]);

/**
 * The scopes a token may hold when `MCP_SCOPES` is unset (Helm, a run from source). It is the list the env templates and every Compose
 * file ship as `MCP_SCOPES`, in the same order; a test fails when any copy differs, so change them together.
 */
export const DefaultMcpScopes = [
  'openid',
  'profile',
  'email',
  'offline_access',
  'semantic:read',
  'semantic:write',
  'conversation:write',
  'conversation:read',
  'conversation:chat',
  'kb:read',
  'kb:write',
  'kb:upload',
  'team:read',
  'user:read',
  // No /mcp tool needs it, so discovery leaves it out (McpToolScopes). It
  // stays in the cap so a client registered with it, and the tokens it holds,
  // keep working.
  'usergroup:read',
  'config:read',
  'agent:read',
  'agent:execute',
  'connector:read',
  'connector:write',
  'connector:sync',
  'code:read',
  'project:read',
  'project:write',
  'project:delete',
];

/** The stock `MCP_SCOPES` list as an earlier release shipped it, before `semantic:read` and `conversation:read` were added. */
const McpScopesV1: readonly string[] = DefaultMcpScopes.filter(
  (s) => s !== 'semantic:read' && s !== 'conversation:read',
);

/**
 * Every stock `MCP_SCOPES` list that shipped, by version (`MCP_SCOPES_VERSION`). A new release that changes the list adds a version here and
 * sets the new number in the env templates and Compose files, so an operator's line is read against the list it was copied from.
 */
export const McpScopesVersions: Readonly<Record<number, readonly string[]>> = {
  1: McpScopesV1,
  2: DefaultMcpScopes,
};

/** The version an `MCP_SCOPES_VERSION` that is not set means: the first list that shipped. */
export const DefaultMcpScopesVersion = 1;

/**
 * The stock scopes the operator removed: in the shipped list of the operator's version and absent from `mcpScopes`. Scopes added in later
 * versions are not removed. A version that is not a shipped one fails closed: every stock scope missing from the line is removed
 * (`onUnknownVersion` is called once with the raw value, for a warning).
 */
export function removedStockMcpScopes(
  mcpScopes: ReadonlySet<string>,
  version?: string,
  onUnknownVersion?: (raw: string) => void,
): Set<string> {
  const raw = (version ?? '').trim();
  const shipped =
    raw === ''
      ? McpScopesVersions[DefaultMcpScopesVersion]
      : /^\d+$/.test(raw)
        ? McpScopesVersions[Number(raw)]
        : undefined;
  if (shipped === undefined) {
    onUnknownVersion?.(raw);
    return new Set(DefaultMcpScopes.filter((s) => !mcpScopes.has(s)));
  }
  return new Set(shipped.filter((s) => !mcpScopes.has(s)));
}

/**
 * Scopes the CLI/agent preset mints. Dynamic Client Registration defaults
 * to this set, and the first-party device app (`pipeshub-agent`) to this set
 * plus `offline_access` (`DEVICE_APP_SCOPES`, so device logins get a refresh
 * token), both intersected with instance MCP_SCOPES. Never grant
 * `client_credentials` to the first-party device app: the grant carries no
 * identity of its own, so AuthMiddleware resolves its tokens to the app's
 * `createdBy` and they run as that person. DCR needs no such care — it
 * refuses the grant outright, in OAuthDcrService and again in
 * `createDynamicClient`.
 */
export const AgentMcpScopes = [
  'conversation:chat',
  'semantic:write',
  'kb:read',
  // Lets an agent fill an empty workspace: create a collection and upload into
  // it. Delete stays out of the preset.
  'kb:write',
  'kb:upload',
  'user:read',
  'connector:read',
  // Lets an agent add a web source (pipeshub_add_web_source): create the
  // connector, save its start URL and start the crawl.
  'connector:write',
  'connector:sync',
  'code:read',
  // Lets the CLI push a local repository to be indexed (the Local Repository API).
  'code:write',
] as const;

/**
 * The scopes the `/mcp` tools use: the scope each route they call requires,
 * both in Node and in the Python service it forwards to, plus `offline_access`
 * so MCP clients get a refresh token. Clients such as Claude Code request
 * every scope in `scopes_supported`, so discovery advertises only these.
 * MCP_SCOPES stays the cap on service tokens, dynamically registered clients
 * and the device login app. An app registered in Developer settings is capped by
 * its creator's role instead (`AdminOnlyScopes`), and so is a personal access
 * token (less any stock DefaultMcpScopes entry MCP_SCOPES leaves out).
 */
export const McpToolScopes = [
  'offline_access',
  // pipeshub_search: Node accepts semantic:read too, but the Python search
  // route it forwards to requires semantic:write.
  'semantic:write',
  'conversation:chat',
  'agent:read',
  'agent:execute',
  'kb:read',
  'kb:write',
  'kb:upload',
  'connector:read',
  'connector:write',
  'connector:sync',
  'config:read',
  'user:read',
  'team:read',
  'code:read',
] as const;

/** The MCP_SCOPES the `/mcp` tools use, in MCP_SCOPES order. */
export function mcpDiscoveryScopes(mcpScopes: readonly string[]): string[] {
  const used = new Set<string>(McpToolScopes);
  return mcpScopes.filter((scope) => used.has(scope));
}

export const ScopeCategories = [
  'Identity',
  'Access',
  'Organization',
  'Users',
  'User Groups',
  'Teams',
  'Knowledge Base',
  'Semantic',
  'Conversations',
  'Agents',
  'MCP Servers',
  'Toolsets',
  'Projects',
  'Prompt Library',
  'Notifications',
  'Connectors',
  'Code',
  'Configuration',
  'Crawling',
];

export function validateScopes(requestedScopes: string[]): {
  valid: boolean;
  invalid: string[];
} {
  const validScopeNames = Object.keys(OAuthScopes);
  const invalid = requestedScopes.filter(
    (scope) => !validScopeNames.includes(scope),
  );
  return {
    valid: invalid.length === 0,
    invalid,
  };
}

export function getScopesByCategory(category: string): ScopeDefinition[] {
  return Object.values(OAuthScopes).filter(
    (scope) => scope.category === category,
  );
}

export function getAllScopesGroupedByCategory(): Record<
  string,
  ScopeDefinition[]
> {
  const grouped: Record<string, ScopeDefinition[]> = {};
  for (const category of ScopeCategories) {
    grouped[category] = getScopesByCategory(category);
  }
  return grouped;
}

export function getAllowedScopeNamesForRole(isAdmin: boolean): string[] {
  if (isAdmin) {
    return Object.keys(OAuthScopes);
  }
  return Object.keys(OAuthScopes).filter(
    (scope) => !AdminOnlyScopes.has(scope),
  );
}

export function getScopesGroupedByCategoryForRole(
  isAdmin: boolean,
): Record<string, ScopeDefinition[]> {
  const allowedScopeNames = new Set(getAllowedScopeNamesForRole(isAdmin));
  const grouped = getAllScopesGroupedByCategory();
  const filtered: Record<string, ScopeDefinition[]> = {};

  for (const [category, scopes] of Object.entries(grouped)) {
    filtered[category] = scopes.filter((scope) =>
      allowedScopeNames.has(scope.name),
    );
  }

  return filtered;
}

export function isValidScope(scope: string): boolean {
  return scope in OAuthScopes;
}

export function getScopeDefinition(scope: string): ScopeDefinition | undefined {
  return OAuthScopes[scope];
}
