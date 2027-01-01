/**
 * Knowledge-graph entity tools for MCP clients: the in-product agent's entity
 * tools, as two tools with an `action` each.
 *
 * - `pipeshub_entities`: `search` (entities by name: departments, topics,
 *   record groups, people, organizations, record titles, named entities),
 *   `records` (an entity's readable records), `co_mentioned` (the named
 *   entities mentioned with one).
 * - `pipeshub_find_records`: `by_person` (records linked to a person by role),
 *   `by_value` (records mentioning a date range, amount, quantity or
 *   percentage), `by_entities` (passages inside the records naming people,
 *   companies or products).
 *
 * What a deployment serves differs (entity store, named-entity extraction,
 * the `ENTITY_SEARCH_TOOL` switch), so the query service reports it per caller
 * (`GET /search/entities/capabilities`) and only those actions are mounted: a
 * tool with none is not registered, and an action not offered is not in its
 * `action` enum. Each forwards the caller's own bearer token to the query
 * service, which checks the OAuth scope, every record's ACL and the connected
 * app's limit, and refuses an action its deployment does not serve.
 *
 * While the query service cannot be asked and the caller's last answer is not
 * known, both tools are listed as temporarily unavailable, with no action
 * named, so an outage does not read as "not offered here".
 */

import { z } from 'zod';
import { AIServiceCommand } from '../../libs/commands/ai_service/ai.service.command';
import { HttpMethod } from '../../libs/enums/http-methods.enum';
import { unansweredKind } from '../../libs/errors/backend-error';
import { serverFailureMessage } from '../../libs/errors/reader-friendly';
import { OFFERED_PERSON_ROLES } from '../../libs/validators/person-roles';
import { ToolRegistrar } from './code-graph.tools';

interface ToolResult {
  [key: string]: unknown;
  content: Array<{ type: 'text'; text: string }>;
  isError?: boolean;
}

export interface EntityToolDeps {
  aiBackend: string;
  authorization: string;
}

/** What the query service serves this caller; see `entity_tools.capabilities_of`. */
export interface EntityCapabilities {
  entitySearch: boolean;
  entityRecords: boolean;
  namedEntities: boolean;
  coMentions: boolean;
  recordsByValue: boolean;
  recordsByEntities: boolean;
  recordsByPerson: boolean;
}

export const NO_ENTITY_CAPABILITIES: EntityCapabilities = {
  entitySearch: false,
  entityRecords: false,
  namedEntities: false,
  coMentions: false,
  recordsByValue: false,
  recordsByEntities: false,
  recordsByPerson: false,
};

/** Every action, for the admin tool list: it names what `/mcp` can serve anywhere. */
export const ALL_ENTITY_CAPABILITIES: EntityCapabilities = {
  entitySearch: true,
  entityRecords: true,
  namedEntities: true,
  coMentions: true,
  recordsByValue: true,
  recordsByEntities: true,
  recordsByPerson: true,
};

export const ENTITIES_TOOL = 'pipeshub_entities';
export const FIND_RECORDS_TOOL = 'pipeshub_find_records';
export const ENTITY_TOOL_NAMES = [ENTITIES_TOOL, FIND_RECORDS_TOOL] as const;

export type EntitiesAction = 'search' | 'records' | 'co_mentioned';
export type FindRecordsAction = 'by_person' | 'by_value' | 'by_entities';

const READ_ONLY = {
  readOnlyHint: true,
  destructiveHint: false,
  idempotentHint: true,
  openWorldHint: false,
};

// Inside the MCP client's own wait; the linking model call is the slow part.
const TIMEOUT_MS = 60_000;

// What a search can be narrowed to; people and organizations come back only
// from a search of every type (`EntityType` in the published spec).
const SEARCH_ENTITY_TYPES = [
  'department',
  'category',
  'subcategory',
  'topic',
  'language',
  'record_group',
  'record',
] as const;
// What `records` lists for: any type a search returns.
const RECORD_ENTITY_TYPES = [
  ...SEARCH_ENTITY_TYPES,
  'person',
  'organization',
] as const;
const NAMED_ENTITY_TYPE = 'named_entity';
// The query service's linking.mentions.MAX_MENTIONS: names past it would not be looked up.
const MAX_MENTIONS = 5;

/** The actions each tool serves for these capabilities, in a fixed order. */
export function entityActions(caps: EntityCapabilities): {
  entities: EntitiesAction[];
  findRecords: FindRecordsAction[];
} {
  const entities: EntitiesAction[] = [];
  if (caps.entitySearch) entities.push('search');
  if (caps.entityRecords) entities.push('records');
  if (caps.coMentions) entities.push('co_mentioned');
  const findRecords: FindRecordsAction[] = [];
  if (caps.recordsByPerson) findRecords.push('by_person');
  if (caps.recordsByValue) findRecords.push('by_value');
  if (caps.recordsByEntities) findRecords.push('by_entities');
  return { entities, findRecords };
}

/** The capabilities left once an admin's turned-off tools are taken out, so
 *  neither the tool nor the instructions that name it are served. */
export function withoutDisabledEntityTools(
  caps: EntityCapabilities,
  disabledTools: readonly string[],
): EntityCapabilities {
  const out = { ...caps };
  if (disabledTools.includes(ENTITIES_TOOL)) {
    out.entitySearch = false;
    out.entityRecords = false;
    out.coMentions = false;
  }
  if (disabledTools.includes(FIND_RECORDS_TOOL)) {
    out.recordsByPerson = false;
    out.recordsByValue = false;
    out.recordsByEntities = false;
  }
  return out;
}

/** The tools these capabilities mount. */
export function entityToolNames(caps: EntityCapabilities): string[] {
  const { entities, findRecords } = entityActions(caps);
  return [
    ...(entities.length ? [ENTITIES_TOOL] : []),
    ...(findRecords.length ? [FIND_RECORDS_TOOL] : []),
  ];
}

// ---------------------------------------------------------------------------
// Guidance: the query service writes it with the in-product agent's tool
// names, which an MCP client cannot call. Each is rewritten to the MCP call
// that does the same; the arguments are already this tool's (snake_case).
// ---------------------------------------------------------------------------
const CALL_RENAMES: Array<[string, string]> = [
  ['knowledgegraph__search_entities', `${ENTITIES_TOOL}(action="search"`],
  [
    'knowledgegraph__find_records_by_entity',
    `${ENTITIES_TOOL}(action="records"`,
  ],
  [
    'knowledgegraph__find_co_mentioned_entities',
    `${ENTITIES_TOOL}(action="co_mentioned"`,
  ],
  [
    'knowledgegraph__find_records_by_person',
    `${FIND_RECORDS_TOOL}(action="by_person"`,
  ],
  [
    'knowledgegraph__find_records_by_value',
    `${FIND_RECORDS_TOOL}(action="by_value"`,
  ],
  [
    'knowledgegraph__search_by_entities',
    `${FIND_RECORDS_TOOL}(action="by_entities"`,
  ],
];

const NAVIGATE_CALL = 'pipeshub_get_record_content(mode="navigate")';

/** The highest page the service reaches by number (`MAX_PAGE_WALK`); past it only a cursor goes on. */
const MAX_PAGE = 50;

/**
 * The page that continues a navigate answer, or undefined when no page number does. Page N skips
 * (N-1) * limit rows, so the next page is a number only when the shown page ended on a multiple of
 * the limit: a short page (the scan stopped at its budget) is continued by its cursor alone.
 */
function nextPageOf(text: string, limit: number): number | undefined {
  // The heading line itself: a node named "Children 1-100" can appear in Path: or a row before it.
  const shown = /^Children \d+-(\d+)(?: of (?:at least )?\d+)?:$/m.exec(text);
  const next = shown !== null ? Number(shown[1]) / limit + 1 : NaN;
  return Number.isInteger(next) && next <= MAX_PAGE ? next : undefined;
}

/** The arguments of the listing a navigate answer came from that a page of it must repeat, as the tool takes them. */
function listingArgs(listing: Record<string, unknown>): string {
  const args: string[] = [];
  for (const key of ['limit', 'depth']) {
    const value = listing[key];
    if (typeof value === 'string' || typeof value === 'number')
      args.push(`${key}=${String(value)}`);
  }
  if (Array.isArray(listing.nodeTypes))
    args.push(`nodeTypes=${JSON.stringify(listing.nodeTypes.map(String))}`);
  for (const key of [
    'createdAfter',
    'createdBefore',
    'modifiedAfter',
    'modifiedBefore',
  ])
    if (typeof listing[key] === 'string')
      args.push(`${key}=${JSON.stringify(listing[key])}`);
  return args.join(', ');
}

const NO_PAGE_HINT =
  'more children exist that no page number reaches from here: pipeshub_get_record_content(mode="navigate") again with a larger limit (up to 200), nodeTypes, or a createdAfter/createdBefore/modifiedAfter/modifiedBefore range narrows the listing';

/**
 * `listing`: the query of the navigate call `text` answers (limit, depth, nodeTypes, date range),
 * so a page hint continues that listing and not an unfiltered one.
 */
export function rewriteGuidance(
  text: string,
  listing: Record<string, unknown> = {},
): string {
  let out = text
    // Read a record: the agent's fetch takes a list, the MCP read one id at a time.
    .replace(
      /knowledgegraph__fetch_record\(record_ids=\[([^\]]*)\](?:,\s*start_block=(\d+))?\)/g,
      (_m, ids: string, block?: string) => {
        const list = ids
          .split(',')
          .map((id) => id.trim())
          .filter(Boolean);
        const extra = block ? `, startBlock=${block}` : '';
        if (list.length === 1)
          return `pipeshub_get_record_content(mode="content", recordId=${list[0]}${extra})`;
        return `pipeshub_get_record_content(mode="content", recordId=...)${extra ? ` (${extra.slice(2)})` : ''} for each of [${list.join(', ')}]`;
      },
    )
    .replace(
      /knowledgegraph__navigate\(node_id=/g,
      'pipeshub_get_record_content(mode="navigate", nodeId=',
    )
    .replace(
      /\bknowledgegraph__navigate\b/g,
      'pipeshub_get_record_content(mode="navigate")',
    )
    // The tool takes no cursor: a page number continues the listing where one does.
    .replace(
      /(?<![\w."])navigate\(([^)]*?),?(?<!\s)\s*cursor="[^"]*"\)( for more)?/g,
      (_m, args: string, more: string | undefined) => {
        const limit = Number(listing.limit ?? 50);
        const page = nextPageOf(text, limit > 0 ? limit : 50);
        if (page === undefined) return NO_PAGE_HINT;
        const at = args.trim() !== '' ? `${args}, ` : '';
        return `navigate(${at}page=${String(page)})${more ?? ''}`;
      },
    )
    // The agent's bare navigate(...) hints, snake_case arguments included.
    .replace(/(?<![\w."])navigate\(([^)]*)\)/g, (_m, args: string) => {
      const extra = /\bpage=/.test(args) ? listingArgs(listing) : '';
      const mapped = [args.replace(/\bnode_id=/g, 'nodeId=').trim(), extra]
        .filter(Boolean)
        .join(', ');
      return `${NAVIGATE_CALL.slice(0, -1)}${mapped !== '' ? `, ${mapped}` : ''})`;
    })
    // pipeshub_search has no entity scope: what it can still do is search the words.
    .replace(
      /knowledgegraph__search\(([^)]*?),?(?<!\s)\s*entity_ids=\[[^\]]*\]\)/g,
      'pipeshub_search($1)',
    )
    .replace(/\bknowledgegraph__search\(/g, 'pipeshub_search(')
    .replace(/\bknowledgegraph__search\b(?!_)/g, 'pipeshub_search');
  for (const [internal, call] of CALL_RENAMES) {
    out = out
      .replace(new RegExp(`\\b${internal}\\(\\)`, 'g'), `${call})`)
      .replace(new RegExp(`\\b${internal}\\(`, 'g'), `${call}, `)
      .replace(new RegExp(`\\b${internal}\\b`, 'g'), `${call})`);
  }
  return out;
}

/** Rewrites the guidance fields of a JSON answer, not the entities or passages it returns. */
function rewriteFields(data: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = { ...data };
  for (const key of ['text', 'entities', 'message', 'note', 'incompleteNote']) {
    const value = out[key];
    if (typeof value === 'string') out[key] = rewriteGuidance(value);
  }
  for (const key of ['notes', 'kindNotes']) {
    if (Array.isArray(out[key]))
      out[key] = (out[key] as unknown[]).map((n) =>
        typeof n === 'string' ? rewriteGuidance(n) : n,
      );
  }
  return out;
}

/** What an entity tool answers while the query service cannot be reached. */
export const ENTITY_LOOKUP_UNAVAILABLE_MESSAGE =
  "PipesHub's search service is temporarily unavailable, so people, entities and records could not be looked up. Try again in a minute.";

function errorResult(message: string): ToolResult {
  return {
    content: [{ type: 'text', text: JSON.stringify({ error: message }) }],
    isError: true,
  };
}

async function post(
  deps: EntityToolDeps,
  path: string,
  body: Record<string, unknown>,
): Promise<ToolResult> {
  try {
    const response = await new AIServiceCommand<Record<string, unknown>>({
      uri: `${deps.aiBackend}/api/v1${path}`,
      method: HttpMethod.POST,
      headers: {
        Authorization: deps.authorization,
        'Content-Type': 'application/json',
      },
      body: dropUndefined(body),
      timeoutMs: TIMEOUT_MS,
      maxAttempts: 1,
    }).execute();
    const data: Record<string, unknown> = response.data ?? {};
    if (response.statusCode >= 400) {
      const detail = data.detail ?? data.message ?? data.error;
      return errorResult(
        rewriteGuidance(
          typeof detail === 'string'
            ? detail
            : `request failed (${response.statusCode})`,
        ),
      );
    }
    const shaped = rewriteFields(data);
    // A listing is the agent's rendered text: hand it over as text, not as a JSON string.
    const text =
      Object.keys(shaped).length === 1 && typeof shaped.text === 'string'
        ? shaped.text
        : JSON.stringify(shaped);
    return { content: [{ type: 'text', text }] };
  } catch (error: unknown) {
    // The call's own `upstream.call.end` line says why; the client's text is not for a reader.
    return errorResult(
      unansweredKind(error)
        ? ENTITY_LOOKUP_UNAVAILABLE_MESSAGE
        : serverFailureMessage('look up people, entities and records'),
    );
  }
}

function dropUndefined(body: Record<string, unknown>): Record<string, unknown> {
  return Object.fromEntries(
    Object.entries(body).filter(([, value]) => value !== undefined),
  );
}

function missing(action: string, ...names: string[]): ToolResult {
  return errorResult(
    `action "${action}" needs ${names.map((n) => `\`${n}\``).join(' and ')}.`,
  );
}

// ---------------------------------------------------------------------------
// Capabilities
// ---------------------------------------------------------------------------
// The budget of both attempts and the wait between them.
const CAPS_TIMEOUT_MS = 5_000;
const CAPS_ATTEMPTS = 2;
const CAPS_TTL_MS = 60_000;
const CAPS_MAX_ENTRIES = 10_000;
// shortcut: per-process cache, so a flag turned on or off can take up to the
// TTL to change the listing on each replica; every route checks its own gate,
// so a stale listing can only offer an action that is then refused. An entry
// past the TTL is kept for that reason too: it is served during an outage.
const capsCache = new Map<string, { caps: EntityCapabilities; at: number }>();

function asCapabilities(data: unknown): EntityCapabilities | undefined {
  if (!data || typeof data !== 'object') return undefined;
  const record = data as Record<string, unknown>;
  const caps = { ...NO_ENTITY_CAPABILITIES };
  for (const key of Object.keys(caps) as Array<keyof EntityCapabilities>) {
    const value = record[key];
    if (typeof value !== 'boolean') return undefined;
    caps[key] = value;
  }
  return caps;
}

/**
 * Which entity actions the caller is served, asked of the query service with
 * the caller's token and cached per caller. A deployment's flags are never
 * guessed, since guessing on would list tools that deployment turned off:
 * during an outage this is the caller's own last answer, however old, or
 * undefined when there is none. A refusal, or an answer that cannot be read,
 * serves nothing.
 */
export async function callerEntityCapabilities(
  deps: EntityToolDeps,
  cacheKey: string,
): Promise<EntityCapabilities | undefined> {
  const hit = capsCache.get(cacheKey);
  if (hit && Date.now() - hit.at < CAPS_TTL_MS) return hit.caps;
  // Read again when it is needed: a refusal of another request may have deleted it meanwhile.
  const lastAnswer = (): EntityCapabilities | undefined =>
    capsCache.get(cacheKey)?.caps;
  try {
    const response = await new AIServiceCommand<unknown>({
      uri: `${deps.aiBackend}/api/v1/search/entities/capabilities`,
      method: HttpMethod.GET,
      headers: { Authorization: deps.authorization },
      timeoutMs: CAPS_TIMEOUT_MS,
      maxAttempts: CAPS_ATTEMPTS,
    }).execute();
    if (response.statusCode >= 500 || response.statusCode === 429)
      return lastAnswer();
    if (response.statusCode >= 400) {
      // Refused: an earlier answer no longer holds for this token.
      capsCache.delete(cacheKey);
      return NO_ENTITY_CAPABILITIES;
    }
    const caps = asCapabilities(response.data);
    if (!caps) return NO_ENTITY_CAPABILITIES;
    if (capsCache.size >= CAPS_MAX_ENTRIES) capsCache.clear();
    capsCache.set(cacheKey, { caps, at: Date.now() });
    return caps;
  } catch (error: unknown) {
    return unansweredKind(error) ? lastAnswer() : NO_ENTITY_CAPABILITIES;
  }
}

/** Forgets the cached capabilities, so a test can change what the service answers. */
export function resetEntityCapabilitiesCache(): void {
  capsCache.clear();
}

// ---------------------------------------------------------------------------
// Instructions
// ---------------------------------------------------------------------------
/** Appended to the server's instructions for a caller with at least one entity action. */
export function entityInstructions(caps: EntityCapabilities): string {
  const { entities, findRecords } = entityActions(caps);
  if (!entities.length && !findRecords.length) return '';
  const lines = ['', '', '## People, entities and values', ''];
  if (entities.includes('search'))
    lines.push(
      `- A named thing (project, channel, customer, colleague, title): \`${ENTITIES_TOOL}\` \`action:"search"\` gives its \`entityId\`; \`action:"records"\` lists its records.`,
    );
  if (findRecords.includes('by_person'))
    lines.push(
      `- A person's records ("mine": \`person:"me"\`): \`${FIND_RECORDS_TOOL}\` \`action:"by_person"\`.`,
    );
  if (findRecords.includes('by_value'))
    lines.push(
      `- A value ("deals over $50k"): \`${FIND_RECORDS_TOOL}\` \`action:"by_value"\`.`,
    );
  if (entities.includes('co_mentioned'))
    lines.push(
      `- Who or what comes up with an entity: \`${ENTITIES_TOOL}\` \`action:"co_mentioned"\` with entity ids.`,
    );
  if (findRecords.includes('by_entities'))
    lines.push(
      `- Records naming given people or products: \`${FIND_RECORDS_TOOL}\` \`action:"by_entities"\`.`,
    );
  lines.push(
    '',
    'Read an id with `pipeshub_get_record_content`; a `Continue with:` call means more.',
  );
  return lines.join('\n');
}

/** Appended instead of `entityInstructions` when what the caller is served could not be asked. */
export function unavailableEntityInstructions(
  names: readonly string[],
): string {
  if (!names.length) return '';
  return `

## People, entities and values

PipesHub's search service was unavailable when this session started, so what ${names.map((n) => `\`${n}\``).join(' and ')} can do is not known yet. List the tools again in a minute.`;
}

// ---------------------------------------------------------------------------
// Tools
// ---------------------------------------------------------------------------
/**
 * Registers the named tools for a caller whose capabilities could not be
 * asked: each says so in the listing and answers a call with the outage. No
 * action or argument is published, since which are served is not known; the
 * next request asks again.
 */
export function registerUnavailableEntityTools(
  server: ToolRegistrar,
  names: readonly string[],
): void {
  for (const name of names) {
    server.registerTool(
      name,
      {
        description:
          "Temporarily unavailable: PipesHub's search service could not be reached, so what this " +
          'tool can look up is not known yet. Wait a minute, then list the tools again.',
        annotations: {
          ...READ_ONLY,
          title: name === ENTITIES_TOOL ? 'Entities' : 'Find records',
        },
      },
      () => Promise.resolve(errorResult(ENTITY_LOOKUP_UNAVAILABLE_MESSAGE)),
    );
  }
}

const limit = z
  .number()
  .int()
  .min(1)
  .max(50)
  .optional()
  .describe(
    'Results per page (default 20 for listings, 10 for search; max 50).',
  );
const cursor = z
  .string()
  .min(1)
  .max(4096)
  .optional()
  .describe(
    'From the previous page\'s "Continue with" call; pass it back unchanged.',
  );
const recordTypes = z
  .array(z.string().min(1))
  .max(20)
  .optional()
  .describe('Record types to keep, e.g. FILE, MAIL, TICKET, WEBPAGE.');
const strings = (
  max: number,
  description: string,
): z.ZodOptional<z.ZodArray<z.ZodString>> =>
  z.array(z.string().min(1)).max(max).optional().describe(description);

/**
 * Registers the tools these capabilities serve, with each input published as
 * a closed object as the code-graph tools are (see `registerCodeGraphTools`).
 */
export function registerEntityTools(
  server: ToolRegistrar,
  deps: EntityToolDeps,
  caps: EntityCapabilities,
): string[] {
  const closed: ToolRegistrar = {
    registerTool: (name, config, handler) =>
      server.registerTool(
        name,
        config.inputSchema
          ? {
              ...config,
              inputSchema: z
                .object(config.inputSchema as z.ZodRawShape)
                .meta({ additionalProperties: false }),
            }
          : config,
        handler,
      ),
  };
  return registerEntityToolDefinitions(closed, deps, caps);
}

/** The tool definitions, with each input as a plain shape. Returns the names registered. */
export function registerEntityToolDefinitions(
  server: ToolRegistrar,
  deps: EntityToolDeps,
  caps: EntityCapabilities,
): string[] {
  const { entities, findRecords } = entityActions(caps);
  const registered: string[] = [];
  if (entities.length) {
    registerEntities(server, deps, caps, entities);
    registered.push(ENTITIES_TOOL);
  }
  if (findRecords.length) {
    registerFindRecords(server, deps, findRecords);
    registered.push(FIND_RECORDS_TOOL);
  }
  return registered;
}

function registerEntities(
  server: ToolRegistrar,
  deps: EntityToolDeps,
  caps: EntityCapabilities,
  actions: EntitiesAction[],
): void {
  const named = (list: readonly string[]): string[] =>
    caps.namedEntities ? [...list, NAMED_ENTITY_TYPE] : [...list];
  const searchTypes = named(SEARCH_ENTITY_TYPES);
  const recordTypesOf = named(RECORD_ENTITY_TYPES);
  const shape: Record<string, z.ZodType> = {
    action: z
      .enum(actions as [EntitiesAction, ...EntitiesAction[]])
      .describe(
        [
          actions.includes('search') &&
            '`search` — entities by name or description; needs `query`.',
          actions.includes('records') &&
            '`records` — every readable record of one entity, newest first; needs `entity_id` and `entity_type` from `search`.',
          actions.includes('co_mentioned') &&
            '`co_mentioned` — the people, organizations, products ... mentioned in the records that mention one entity, most first; needs `entity_ids` (from `search`, or an earlier answer).',
        ]
          .filter(Boolean)
          .join(' '),
      ),
  };
  if (actions.includes('search')) {
    shape.query = z
      .string()
      .min(1)
      .max(500)
      .optional()
      .describe('search: the name or description to look up.');
    shape.entity_types = z
      .array(z.enum(searchTypes as [string, ...string[]]))
      .max(10)
      .optional()
      .describe(
        `search: types to keep (${searchTypes.join(', ')}). People and organizations come back only when this is omitted. Omit unless the user named the kind of thing; a name does not tell you its type.`,
      );
    if (caps.namedEntities)
      shape.named_entity_kinds = strings(
        10,
        'search: kinds of named entity to keep, e.g. organization, product, event, location.',
      );
  }
  if (actions.includes('records')) {
    shape.entity_id = z
      .string()
      .min(1)
      .max(256)
      .optional()
      .describe('records: an `entityId` from `search`.');
    shape.entity_type = z
      .enum(recordTypesOf as [string, ...string[]])
      .optional()
      .describe("records: that entity's `entityType`.");
    shape.record_types = recordTypes;
    shape.cursor = cursor;
  }
  if (actions.includes('co_mentioned')) {
    shape.entity_ids = strings(
      20,
      'co_mentioned: every id returned for the one entity (its aliases too).',
    );
    shape.kinds = strings(
      20,
      'co_mentioned: kinds to list, e.g. person, organization, product. Emails and phones only when named here.',
    );
  }
  shape.limit = limit;

  server.registerTool(
    ENTITIES_TOOL,
    {
      description:
        "Use to find a named thing in the org's knowledge graph — a department, topic, record " +
        'group (Jira project, Confluence space, Drive folder, Slack channel), person, customer ' +
        `organization or document title${caps.namedEntities ? ', or a product, event or place named in documents' : ''} — ` +
        'and what is connected to it. Only what you can read is returned; an entity you cannot ' +
        'reach and one with no readable records answer alike. Next: read a record with ' +
        'pipeshub_get_record_content, or search its content with pipeshub_search.',
      inputSchema: shape,
      annotations: { ...READ_ONLY, title: 'Entities' },
    },
    async (args) => {
      const action = args.action as EntitiesAction;
      if (!actions.includes(action))
        return errorResult(
          `action "${action}" is not available here; use one of ${actions.join(', ')}.`,
        );
      if (action === 'search') {
        if (typeof args.query !== 'string' || !args.query.trim())
          return missing(action, 'query');
        return post(deps, '/search/entities', {
          query: args.query,
          entityTypes: args.entity_types,
          namedEntityKinds: caps.namedEntities
            ? args.named_entity_kinds
            : undefined,
          limit:
            typeof args.limit === 'number'
              ? Math.min(args.limit, 25)
              : undefined,
        });
      }
      if (action === 'records') {
        if (!args.entity_id || !args.entity_type)
          return missing(action, 'entity_id', 'entity_type');
        return post(deps, '/search/entities/records', {
          entityId: args.entity_id,
          entityType: args.entity_type,
          recordTypes: args.record_types,
          limit: args.limit,
          cursor: args.cursor,
        });
      }
      if (!Array.isArray(args.entity_ids) || !args.entity_ids.length)
        return missing(action, 'entity_ids');
      return post(deps, '/search/entities/co-mentioned', {
        entityIds: args.entity_ids,
        kinds: args.kinds,
        limit: args.limit,
      });
    },
  );
}

function registerFindRecords(
  server: ToolRegistrar,
  deps: EntityToolDeps,
  actions: FindRecordsAction[],
): void {
  const shape: Record<string, z.ZodType> = {
    action: z
      .enum(actions as [FindRecordsAction, ...FindRecordsAction[]])
      .describe(
        [
          actions.includes('by_person') &&
            '`by_person` — records a person is linked to by role, newest first; needs `person`.',
          actions.includes('by_value') &&
            '`by_value` — records that mention a date range, amount, quantity or percentage, however written; needs at least one bound.',
          actions.includes('by_entities') &&
            '`by_entities` — the best passages inside the records that mention named people, organizations, products or places; needs `mentions`.',
        ]
          .filter(Boolean)
          .join(' '),
      ),
  };
  if (actions.includes('by_person')) {
    shape.person = z
      .string()
      .min(1)
      .max(320)
      .optional()
      .describe('by_person: a full name, an email, or "me".');
    shape.roles = z
      .array(z.enum(OFFERED_PERSON_ROLES))
      .max(OFFERED_PERSON_ROLES.length)
      .optional()
      .describe('by_person: roles to keep; omit for every role.');
  }
  if (actions.includes('by_value')) {
    shape.kinds = strings(
      20,
      'by_value: value kinds, e.g. date, currency, percentage, dimension.',
    );
    shape.name = z
      .string()
      .min(1)
      .max(200)
      .optional()
      .describe(
        'by_value: a company, person or product the records must also mention.',
      );
    shape.entity_ids = strings(
      20,
      'by_value: entity ids from pipeshub_entities the records must mention.',
    );
    shape.date_from = z
      .string()
      .max(64)
      .optional()
      .describe('by_value: earliest date mentioned, ISO 8601.');
    shape.date_to = z
      .string()
      .max(64)
      .optional()
      .describe('by_value: latest date mentioned, ISO 8601.');
    shape.amount_min = z
      .number()
      .optional()
      .describe('by_value: minimum amount.');
    shape.amount_max = z
      .number()
      .optional()
      .describe('by_value: maximum amount.');
    shape.currency = z
      .string()
      .max(16)
      .optional()
      .describe('by_value: ISO currency code, e.g. USD.');
    shape.quantity_min = z
      .number()
      .optional()
      .describe('by_value: minimum quantity in SI units.');
    shape.quantity_max = z
      .number()
      .optional()
      .describe('by_value: maximum quantity in SI units.');
    shape.dimension = z
      .string()
      .max(64)
      .optional()
      .describe(
        "by_value: the quantity's dimension, e.g. time, length, mass, data.",
      );
    shape.percent_min = z
      .number()
      .optional()
      .describe('by_value: minimum percentage as a fraction (0.2 is 20%).');
    shape.percent_max = z
      .number()
      .optional()
      .describe('by_value: maximum percentage as a fraction.');
    shape.source_ids = strings(
      50,
      'by_value: app or knowledge base ids to look in.',
    );
  }
  if (actions.includes('by_person') || actions.includes('by_value')) {
    shape.record_types = recordTypes;
    shape.cursor = cursor;
  }
  if (actions.includes('by_entities')) {
    shape.mentions = z
      .array(
        z.object({
          name: z.string().min(1).max(200),
          kind: z
            .string()
            .max(64)
            .optional()
            .describe(
              'person, organization, product, event, location, ... when known.',
            ),
        }),
      )
      .min(1)
      .max(MAX_MENTIONS)
      .optional()
      .describe(
        'by_entities: the names to look up, e.g. [{"name": "Acme Robotics", "kind": "organization"}].',
      );
    shape.match = z
      .enum(['any', 'all'])
      .optional()
      .describe(
        'by_entities: "all" keeps records that mention every name; default "any".',
      );
    shape.query = z
      .string()
      .max(1000)
      .optional()
      .describe(
        'by_entities: what to look for inside those records; the names when omitted.',
      );
  }
  shape.limit = limit;

  server.registerTool(
    FIND_RECORDS_TOOL,
    {
      description:
        'Use to list records by who they belong to or what they mention, rather than by their words: ' +
        [
          actions.includes('by_person') &&
            "a person's tickets, documents or mail",
          actions.includes('by_value') &&
            'amounts, dates, quantities or percentages',
          actions.includes('by_entities') &&
            'passages about named people, companies or products',
        ]
          .filter(Boolean)
          .join('; ') +
        '. Only records you can read are returned. Next: read one with pipeshub_get_record_content.',
      inputSchema: shape,
      annotations: { ...READ_ONLY, title: 'Find records' },
    },
    async (args) => {
      const action = args.action as FindRecordsAction;
      if (!actions.includes(action))
        return errorResult(
          `action "${action}" is not available here; use one of ${actions.join(', ')}.`,
        );
      if (action === 'by_person') {
        if (typeof args.person !== 'string' || !args.person.trim())
          return missing(action, 'person');
        return post(deps, '/search/records/by-person', {
          person: args.person,
          roles: args.roles,
          recordTypes: args.record_types,
          limit: args.limit,
          cursor: args.cursor,
        });
      }
      if (action === 'by_value') {
        return post(deps, '/search/records/by-value', {
          kinds: args.kinds,
          name: args.name,
          entityIds: args.entity_ids,
          dateFrom: args.date_from,
          dateTo: args.date_to,
          amountMin: args.amount_min,
          amountMax: args.amount_max,
          currency: args.currency,
          quantityMin: args.quantity_min,
          quantityMax: args.quantity_max,
          dimension: args.dimension,
          percentMin: args.percent_min,
          percentMax: args.percent_max,
          recordTypes: args.record_types,
          sourceIds: args.source_ids,
          limit: args.limit,
          cursor: args.cursor,
        });
      }
      if (!Array.isArray(args.mentions) || !args.mentions.length)
        return missing(action, 'mentions');
      return post(deps, '/search/records/by-entities', {
        mentions: args.mentions,
        match: args.match,
        query: args.query,
        limit: typeof args.limit === 'number' ? args.limit : undefined,
      });
    },
  );
}
