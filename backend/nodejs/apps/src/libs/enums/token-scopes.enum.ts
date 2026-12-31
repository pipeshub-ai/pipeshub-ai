export const TokenScopes = Object.freeze({
  SEND_MAIL: 'mail:send',
  FETCH_CONFIG: 'fetch:config',
  PASSWORD_RESET: 'password:reset',
  USER_LOOKUP: 'user:lookup',
  TOKEN_REFRESH: 'token:refresh',
  STORAGE_TOKEN: 'storage:token',
  CONVERSATION_CREATE: 'conversation:create',
  CONVERSATION_PERMISSIONS: 'conversation:permissions',
  CONVERSATION_ERASE: 'conversation:erase',
  CONVERSATION_FORK: 'conversation:fork',
  // The agent-erasure sweeper asking the query service whether an agent's delete committed (H5).
  AGENT_ERASE: 'agent:erase',
  // The usage report and budget notices asking the query service for one org's agent names (WP-51).
  AGENT_NAMES: 'agent:names',
  // Citation checks asking the query service's verifier about one org's citations (MEM-V2-CIT-3b).
  CITATION_VERIFY: 'citation:verify',
  VALIDATE_EMAIL: 'email:validate',
  ENTITY_USER_WRITE: 'entity:user:write',
  PUSH_DOOR_CLOSE: 'push_door:close',
  // Connectors -> Node: who has the addresses a custom source names, in the
  // token's org. Never accepted by the Python services.
  PUSH_ADDRESS_READ: 'push_address:read',
  PUSH_HOLD_CONFIRM: 'push_hold:confirm',
  ORG_EMAIL_VERIFY: 'org:email:verify',
  EMAIL_VERIFIED: 'email:verified',
  DESKTOP_COMMAND: 'desktop:command',
  // Held only by the Python services, on their caller-role lookups, so the
  // global rate limiter can tell those from client traffic (rate-limit.middleware).
  CALLER_ROLE: 'caller:role',
  // Held only by the /mcp handler, on the API calls it makes for a tool call, so
  // they are not counted again and an MCP-audience token is accepted on them
  // (libs/middlewares/mcp-relay.ts). Never sent as an Authorization token.
  MCP_RELAY: 'mcp:relay',
  // Slack bot process only. Narrower than FETCH_CONFIG because the route it
  // guards returns Slack workspace credentials for every org.
  SLACK_BOT_VERIFY: 'slack-bot:verify',
  // The Python services' binding writes (CPD-8): the credential migration,
  // legacy credential routes with CONTROL_PLANE_CREDENTIALS on, the token refresher.
  CONTROL_PLANE_BINDINGS: 'control-plane:bindings',
  // Node -> query: one org's legacy capability facts for the control plane's
  // migration and sync (CPD-7); the org is the token's.
  CAPABILITIES_READ: 'capabilities:read',
  // Node -> query: a user's teams and roles in the token's org (CPD-11's MembershipPort).
  DIRECTORY_READ: 'directory:read',
  // Connectors' clean-up of a removed custom source -> Node: revoke its push clients and remove its service
  // account; the org is the token's. Never accepted by the Python services.
  CUSTOM_SOURCE_REMOVE: 'custom-source:remove',
  // Query -> Node: "this org's agent or instances changed, sync them" (CPD-7's
  // dual write). Never accepted by the Python services.
  CAPABILITIES_SYNC: 'capabilities:sync',
  // Node user and org deletion -> connectors: erase the principal's personal
  // toolset and MCP instances (C-14); the org is the token's. Also Node's check
  // of project files -> connectors: takes away the access a project doesn't
  // give, and can't give any.
  PRINCIPAL_ERASE: 'principal:erase',
  // Node, when a project is opened -> connectors: what the stored project gives
  // a team that already has access to its files; the org is the token's.
  PROJECT_FILES_LEVEL: 'project-files:level',
  // Node's projects -> connectors: give access to a project's files. With a
  // `userId`, for that owner of the collection; without, to make the project's
  // stored owner its owner. The org is the token's.
  PROJECT_FILES_GRANT: 'project-files:grant',
  // Node's memory reconciliation -> connectors: the org's chat-record nodes in
  // memory's own graph collection (memory v2 CHAT-3); the org is the token's.
  MEMORY_GRAPH: 'memory:graph',
  // Connectors' abandoned-upload sweep -> Node: which of the org's chat
  // attachments a message carries. Never accepted by the Python services.
  CONVERSATION_ATTACHMENT_REFS: 'conversation:attachment-refs',
  // The Python services -> Node: which chat files a person may open now through
  // a chat that holds them. Never accepted by the Python services.
  CONVERSATION_FILE_READERS: 'conversation:file-readers',
  // Connectors' janitor -> Node: mark or look up the org's conversations for
  // their lifecycle (an agent's chats on its purge). Never accepted by the
  // Python services.
  CONVERSATION_PURGE: 'conversation:purge',
  // Connectors' project purge -> Node: remove the token's org's projects
  // deleted longer ago than the grace window. Never accepted by the Python services.
  PROJECT_PURGE: 'project:purge',
  // A short-lived link to one record's file, held by the browser that asked for it (knowledge-base download).
  RECORD_DOWNLOAD: 'record:download',
} as const);

// Create a type for the TokenScopes keys
export type TokenScopes = (typeof TokenScopes)[keyof typeof TokenScopes];

// Scopes on tokens held by end users; these are signed with the derived
// user-action key (libs/utils/jwtKeys.ts), never the raw scoped secret.
export const USER_ACTION_TOKEN_SCOPES: ReadonlySet<TokenScopes> =
  new Set<TokenScopes>([
    TokenScopes.PASSWORD_RESET,
    TokenScopes.VALIDATE_EMAIL,
    TokenScopes.TOKEN_REFRESH,
    TokenScopes.ORG_EMAIL_VERIFY,
    TokenScopes.EMAIL_VERIFIED,
    TokenScopes.RECORD_DOWNLOAD,
  ]);

export const isUserActionScope = (scope: string): boolean =>
  (USER_ACTION_TOKEN_SCOPES as ReadonlySet<string>).has(scope);
