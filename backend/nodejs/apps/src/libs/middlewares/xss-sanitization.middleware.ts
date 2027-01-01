import { Request, Response, NextFunction } from 'express';
import xss from 'xss';
import { Logger } from '../services/logger.service';
import { BadRequestError } from '../errors/http.errors';
import { DROPPED_KEYS } from '../utils/dropped-keys';
import { DASHBOARDS_AVAILABLE } from '../../modules/dashboards/availability';
import { pathForLog } from './access-log.middleware';
import {
  containsEncodedScriptTag,
  containsHTMLTag,
  containsXSSPattern,
  nameToCheckForXSS,
  XSS_CHECK_MAX_LENGTH,
} from '../../utils/xss-sanitization';

/**
 * XSS Sanitization Middleware
 * 
 * Automatically sanitizes all string values in req.body, req.query, and req.params
 * to prevent XSS attacks. This middleware is non-breaking and safe for production.
 * 
 * Features:
 * - Recursively sanitizes nested objects and arrays
 * - Preserves data types (numbers, booleans, null, undefined)
 * - Handles edge cases safely
 * - Non-intrusive: continues even if sanitization fails
 * - Production-ready with proper error handling
 * 
 * Usage:
 *   // Apply globally (in app.ts after body parsing)
 *   app.use(xssSanitizationMiddleware);
 */

/**
 * Sanitizes a string using xss library to remove HTML/script tags
 * This is used for final sanitization after validation
 * @param value - The string to sanitize
 * @returns Sanitized string with HTML tags removed
 */
/**
 * SEC-C-17: what one request may hand the sanitizer in strings that hold `<` or `>`. The sanitizer is linear but
 * costs about 200 ns a character, and this middleware runs before authentication on every route, so a 10 MB body
 * of `<` would hold the event loop for seconds. No legitimate request sends megabytes of such text here: a tag is
 * refused by the check before it, and the routes that take free text are exempt above.
 */
export const XSS_MARKUP_BUDGET_CHARS = 2 * 1024 * 1024;

export class MarkupBudgetExceeded extends BadRequestError {
  constructor() {
    super(
      'This request holds more than 2 MiB of text with < or > in it. Send it in smaller parts.',
    );
  }
}

interface MarkupBudget {
  left: number;
}

function sanitizeString(value: string, budget?: MarkupBudget): string {
  if (typeof value !== 'string' || value.length === 0) {
    return value;
  }
  // The sanitizer changes nothing in a string with no angle bracket but its ends' whitespace.
  if (!value.includes('<') && !value.includes('>')) {
    return value.trim();
  }
  if (budget !== undefined) {
    budget.left -= value.length;
    if (budget.left < 0) throw new MarkupBudgetExceeded();
  }

  try {
    return xss(value, {
      stripIgnoreTag: true, // Remove tags that are not in the whitelist
      stripIgnoreTagBody: ['script'], // Remove script tag and its content
      whiteList: {}, // Empty whitelist means no HTML tags are allowed
    }).trim();
  } catch (error) {
    // If sanitization fails, return original value to avoid breaking the request
    Logger.getInstance().warn('XSS sanitization failed for string', {
      error: error instanceof Error ? error.message : String(error),
      valueLength: value.length,
    });
    return value;
  }
}

// As the router matches: a trailing slash and any letter case reach the same handler.
const LOCAL_REPO_PUSH_PATH =
  /^\/api\/v1\/local-repos\/[^/]+\/(files|manifest)\/?$/i;
// A coding session is a transcript: code, HTML and shell output. It is stored as text and shown only as text.
const CODING_SESSION_PATH = /^\/api\/v1\/coding-sessions\/[^/]+\/?$/i;
// Making, saving, previewing and counting a dashboard. Express also serves some addresses with a slash too many.
const DASHBOARD_BODY_PATH =
  /^\/api\/v1\/dashboards(?:\/+[^/]+(?:\/+results)?)?\/*$/i;
// The license install route matches the same way.
const LICENSE_INSTALL_PATH = /^\/api\/v1\/license\/?$/i;
const AGENTS_LIST_PATH = /^\/api\/v1\/agents\/?$/i;
const DASHBOARDS_LIST_PATH = /^\/api\/v1\/dashboards\/*$/i;

// Field paths are built from the request's own keys, so only plain names are
// repeated back; anything else (a key that is itself markup) is not echoed.
const SAFE_FIELD_PATH = /^[A-Za-z0-9_.[\]-]{1,200}$/;

// The two routes that ask a question in OpenAI's format. The router matches the same way.
const OPENAI_CHAT_PATH =
  /^\/api\/v1\/openai\/(chat\/completions|responses)\/?$/i;

/**
 * Everything this server answers itself. A GET for any other address loads a page of the web app (`app.ts`, the static
 * files and the shell): no handler reads its query, and the page shows it only as text, so refusing it here would put
 * a raw JSON error where a page belongs. A new route outside `/api` belongs in this list.
 */
const SERVER_PATH = /^\/(?:api|v1|mcp|slack|\.well-known|auth\.md)(?:\/|$)/i;

const MCP_LOGO_PATH = /^\/api\/v1\/mcp-servers\/instances\/[^/]+\/logo$/;

/**
 * Turns a validation path such as `body.params.arguments.query` into the words
 * a caller needs to find the field: `the field "params.arguments.query"`,
 * `the query parameter "search"` or `the URL parameter "id"`.
 */
function describeField(path: string): string {
  const dot = path.indexOf('.');
  const source = dot === -1 ? path : path.slice(0, dot);
  const field = dot === -1 ? '' : path.slice(dot + 1);
  if (field === '' || !SAFE_FIELD_PATH.test(field)) {
    return 'the request';
  }
  if (source === 'query') {
    return `the query parameter "${field}"`;
  }
  if (source === 'params') {
    return `the URL parameter "${field}"`;
  }
  return `the field "${field}"`;
}

/**
 * Says what was refused and what to change. The angle-bracket hint is only
 * given when the value has something tag-shaped in it; a value refused for
 * `javascript:` or `onclick=` gets no tag hint, and an over-long value is
 * told it is too long rather than that it contains HTML.
 */
function xssRejectionMessage(value: string, field: string): string {
  if (value.length > XSS_CHECK_MAX_LENGTH) {
    return (
      `The value of ${field} is too long: it has more than ${XSS_CHECK_MAX_LENGTH.toLocaleString('en-US')} characters, ` +
      `the most a value may have. Please shorten it and try again.`
    );
  }
  if (containsHTMLTag(value)) {
    return (
      `HTML tags, scripts, and XSS content are not allowed in ${field}. ` +
      `Text in angle brackets, such as <id>, counts as an HTML tag. ` +
      `Please remove any HTML tags and try again.`
    );
  }
  if (containsEncodedScriptTag(value)) {
    return (
      `HTML tags, scripts, and XSS content are not allowed in ${field}. ` +
      `A script tag written in an encoded form, such as &lt;script or %3Cscript, counts. ` +
      `Please remove it and try again.`
    );
  }
  return (
    `HTML tags, scripts, and XSS content are not allowed in ${field}. ` +
    `Script content such as an onclick= handler, a javascript: link or a data:text/html URL counts. ` +
    `Please remove it and try again.`
  );
}

/**
 * The fields of a request that hold free text: a person's question, or the
 * quotes an MCP citations call shows. Each is found by the object it sits on
 * (object identity) rather than by a dotted path a caller could imitate with
 * a key such as "params.arguments.query".
 */
interface QuestionField {
  /** Each object holding free text, and the keys on it that hold it. A route
   *  can carry several such fields (a code search has a pattern and a path),
   *  and a citations call one quote per citation. */
  holders: ReadonlyMap<object, readonly string[]>;
}

/** MCP tools with free-text arguments typed for chat or search, and their names.
 *  `pipeshub_grep`'s pattern is exact text to find, such as `List<String>`. The
 *  code tools take the same fields as their routes in SEARCH_QUESTION_ROUTES:
 *  checked here, `<module>` in a traceback or `on_delete=` in Django code was
 *  refused on /mcp before the exempt route was ever called. */
const MCP_QUESTION_TOOLS = new Map<string, readonly string[]>([
  ['pipeshub_chat', ['query']],
  ['pipeshub_search', ['query']],
  ['pipeshub_search_entities', ['query']],
  ['pipeshub_grep', ['pattern']],
  ['pipeshub_code_search', ['pattern', 'path']],
  ['pipeshub_code_semantic_search', ['query']],
  ['pipeshub_code_read', ['qualified_name', 'file_path']],
  ['pipeshub_code_outline', ['file_path']],
]);

/**
 * The MCP citations tool, and the free-text field of each citation it takes.
 * A quote is text copied from a record, and a Slack message's text is full
 * of angle brackets (`<!here>`, `<@U123>`, `<https://…|label>`), so checking
 * it refused the whole call. The quote is only ever shown as text: the
 * citations card sets it with `textContent` (@pipeshub-ai/mcp,
 * src/mcp-app/citation-viewer.ts `el`).
 */
const MCP_CITATIONS_TOOL = 'pipeshub_show_citations';
const MCP_CITATION_TEXT_FIELDS: readonly string[] = ['quote'];

/** The routes behind those tools, and the field each reads. */
const SEARCH_QUESTION_ROUTES = new Map<string, readonly string[]>([
  ['/api/v1/search', ['query']],
  // /retrieve takes the same plain-text query and renders nothing.
  ['/api/v1/retrieve', ['query']],
  ['/api/v1/search/entities', ['query']],
  ['/api/v1/search/grep', ['pattern']],
  // Source text: a symbol such as `vector<int>::push_back` or `operator<<`, a pattern, a path.
  ['/api/v1/code-graph/search', ['pattern', 'path']],
  ['/api/v1/code-graph/semantic-search', ['query']],
  ['/api/v1/code-graph/read', ['qualified_name', 'file_path']],
  ['/api/v1/code-graph/outline', ['file_path']],
  ['/api/v1/graph/resolve', ['qualifiedName', 'filePath']],
]);

// Exact paths: creating a prompt, and editing one by its id.
const PROMPT_CREATE_PATH = /^\/api\/v1\/prompt-library\/?$/;
const PROMPT_UPDATE_PATH = /^\/api\/v1\/prompt-library\/[0-9a-fA-F]{24}\/?$/;

/**
 * A saved prompt is a chat question kept for later, so its text is free text like the question itself: "explain
 * List<String>" must be stored as typed. The web app shows it only as React text and in the composer's textarea.
 * Published prompts reach other people, so it must never be rendered as HTML. The title is still checked.
 */
function isPromptWrite(req: Request): boolean {
  return (
    (req.method === 'POST' && PROMPT_CREATE_PATH.test(req.path)) ||
    (req.method === 'PATCH' && PROMPT_UPDATE_PATH.test(req.path))
  );
}

/** Where a schedule is made; its `input.query` is the prompt each firing's run asks. */
const SCHEDULES_PATH = '/api/v1/agent-harness/schedules';

/**
 * Where the first organisation is made. Its `setupToken` is a secret the operator may have chosen: it is only compared,
 * never stored or shown, so refusing or rewriting `<` in it would only lock that operator out.
 */
const ORG_CREATE_PATH = '/api/v1/org';

/**
 * Names people give teams, collections, folders and files, and the searches for them. The sanitizer would store the
 * `>` of "Sales > EMEA" as `&gt;`, which the pages, showing names as text, then print, and drop what follows the `<` of
 * "Orders < 50".
 */
const NAME_FIELDS: readonly (readonly [RegExp, readonly string[]])[] = [
  [/^\/api\/v1\/teams(?:\/|$)/i, ['name', 'search']],
  [
    /^\/api\/v1\/knowledgeBase(?:\/|$)/i,
    ['kbName', 'folderName', 'recordName', 'search', 'q'],
  ],
];

function nameFields(path: string): readonly string[] {
  return NAME_FIELDS.find(([route]) => route.test(path))?.[1] ?? [];
}

/** What `validateNoXSS` reads: each name as `nameToCheckForXSS` gives it, everything else as sent. */
function withNamesToCheck<T extends object>(path: string, typed: T): T {
  const fields = nameFields(path).filter((field) =>
    Object.prototype.hasOwnProperty.call(typed, field),
  ) as (keyof T & string)[];
  if (fields.length === 0) return typed;
  const checked = { ...typed };
  for (const field of fields) {
    checked[field] = nameToCheckForXSS(typed[field]) as T[typeof field];
  }
  return checked;
}

/** A `<` that could open markup. Before a space, a digit, `=` or another `<` it is text to every HTML parser. */
const MAY_OPEN_MARKUP = /<(?![ \d=<])/;

/**
 * Puts back, in the sanitized copy, each name in which no `<` can open markup. A tag, a comment or any other markup
 * starts with `<` and a letter, `/`, `!` or `?`, so such a name can hold none, whoever shows it; any other name keeps
 * its sanitized form. Runs after `validateNoXSS`.
 */
function keepNamesAsTyped<T extends object>(
  path: string,
  typed: T,
  sanitized: T,
): T {
  for (const field of nameFields(path) as (keyof T & string)[]) {
    const name: unknown = Object.prototype.hasOwnProperty.call(typed, field)
      ? typed[field]
      : undefined;
    if (typeof name === 'string' && !MAY_OPEN_MARKUP.test(name.trim())) {
      sanitized[field] = name.trim() as T[typeof field];
    }
  }
  return sanitized;
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return Object.prototype.toString.call(value) === '[object Object]';
}

/**
 * Finds the question on a chat or search tool call made through MCP, on
 * the search route MCP calls, and a schedule's prompt, so that one string can
 * be passed through unchecked and unchanged.
 *
 * Why: a question is free text, and people (and AI agents) write things like
 * "cite [Summary of <id>]" or "what does List<String> return?". The web chat
 * already accepts such text, because its routes under /api/v1/conversations/
 * are skipped by this middleware entirely (see below). MCP's chat and search
 * were refused instead, because the MCP request itself (POST /mcp, the
 * question in `params.arguments.query`) and the search route MCP calls
 * (POST /api/v1/search, the question in `query`) were checked like any form.
 *
 * Why this is safe: the question is never rendered as HTML. It is stored as
 * plain text and the web app shows it, and the conversation title cut from
 * it, as React text, which escapes `<` and `>` (frontend
 * app/(main)/chat/components/message-area/expandable-user-query.tsx and
 * app/(main)/chat/sidebar/chat-section-element.tsx). It is also the same
 * text the web chat route already stores unchecked.
 *
 * The same holds for the quotes of an MCP `pipeshub_show_citations` call
 * (see MCP_CITATIONS_TOOL): text copied from a record, shown only as text.
 *
 * Only those strings are passed through. Every other field of these
 * requests (filters, ids, model keys, a citation's `cite`) and every field
 * of every other request is still checked and sanitized as before. Matching is exact and
 * case-sensitive, so a request that does not match is checked as before.
 */
function findQuestionField(req: Request): QuestionField | undefined {
  if (!isPlainObject(req.body)) {
    return undefined;
  }
  const body = req.body;

  if (isPromptWrite(req)) {
    return { holders: new Map([[body, ['content']]]) };
  }
  if (req.method !== 'POST') {
    return undefined;
  }

  if (req.path.replace(/\/$/, '') === ORG_CREATE_PATH) {
    return { holders: new Map([[body, ['setupToken']]]) };
  }

  // The search route MCP's pipeshub_search calls, and the web search box.
  const routeFields = SEARCH_QUESTION_ROUTES.get(req.path.replace(/\/$/, ''));
  if (routeFields !== undefined) {
    return { holders: new Map([[body, routeFields]]) };
  }

  // R36-COVER: a schedule's prompt is the question its run asks, stored and shown as the chat's is. Sanitized, a
  // prompt such as "flag rows where a < b" reached the model as "a &lt; b" and code in it stopped compiling.
  if (req.path.replace(/\/$/, '') === SCHEDULES_PATH) {
    const input = body.input;
    return isPlainObject(input) && typeof input.query === 'string'
      ? { holders: new Map([[input, ['query']]]) }
      : undefined;
  }

  // A JSON-RPC tool call to the MCP endpoint.
  if (req.path === '/mcp' || req.path === '/mcp/') {
    const params = body.params;
    if (
      body.method !== 'tools/call' ||
      !isPlainObject(params) ||
      typeof params.name !== 'string'
    ) {
      return undefined;
    }
    const args = params.arguments;
    if (params.name === MCP_CITATIONS_TOOL) {
      const citations = isPlainObject(args) ? args.citations : undefined;
      if (!Array.isArray(citations)) return undefined;
      const holders = new Map<object, readonly string[]>(
        citations
          .filter(isPlainObject)
          .map((citation) => [citation, MCP_CITATION_TEXT_FIELDS] as const),
      );
      return holders.size > 0 ? { holders } : undefined;
    }
    const fields = MCP_QUESTION_TOOLS.get(params.name);
    return fields !== undefined && isPlainObject(args)
      ? { holders: new Map([[args, fields]]) }
      : undefined;
  }

  return undefined;
}

/**
 * True when `holder[key]` is the request's question field and is no longer
 * than XSS_CHECK_MAX_LENGTH. A longer question is not passed through: it is
 * checked like any other field, which refuses it as too long, so the
 * exemption never lifts the length ceiling the check enforces.
 */
function isQuestionField(
  holder: unknown,
  key: string,
  question: QuestionField | undefined,
): boolean {
  const keys =
    question !== undefined && typeof holder === 'object' && holder !== null
      ? question.holders.get(holder)
      : undefined;
  if (keys === undefined || !keys.includes(key)) {
    return false;
  }
  const text = (holder as Record<string, unknown>)[key];
  return typeof text === 'string' && text.length <= XSS_CHECK_MAX_LENGTH;
}

/**
 * Recursively checks for HTML/XSS content in an object or array
 * Throws an error if HTML is detected
 *
 * @param value - The value to check (can be any type)
 * @param path - Current path in the object (for error messages)
 * @param question - The request's question field, which is not checked
 * @throws BadRequestError if HTML/XSS content is detected
 */
function validateNoXSS(
  value: any,
  path: string = '',
  question?: QuestionField,
): void {
  // Handle null and undefined
  if (value === null || value === undefined) {
    return;
  }

  // Handle strings - check for HTML/XSS using utility function
  if (typeof value === 'string') {
    if (containsXSSPattern(value)) {
      throw new BadRequestError(
        xssRejectionMessage(value, describeField(path)),
      );
    }
    return;
  }

  // Handle primitive types (numbers, booleans, symbols, bigint) - return as-is
  if (
    typeof value !== 'object' ||
    value instanceof Buffer ||
    value instanceof Date ||
    value instanceof RegExp ||
    value instanceof Error
  ) {
    return;
  }

  // Handle arrays - validate each element
  if (Array.isArray(value)) {
    value.forEach((item, index) => {
      validateNoXSS(item, path ? `${path}[${index}]` : `[${index}]`, question);
    });
    return;
  }

  // Handle plain objects - validate each property
  // Check for plain objects (not class instances, Buffers, Dates, etc.)
  if (Object.prototype.toString.call(value) === '[object Object]') {
    for (const key in value) {
      if (Object.prototype.hasOwnProperty.call(value, key)) {
        const propValue = value[key];
        
        // Skip a file multer already read. Only its bytes tell one: a client can write any property name into JSON.
        if (
          propValue &&
          typeof propValue === 'object' &&
          propValue.buffer instanceof Buffer
        ) {
          // This is likely a multer file object - skip validation
          continue;
        }

        // A chat or search question is free text, never rendered as HTML.
        // See findQuestionField for why it is not checked.
        if (isQuestionField(value, key, question)) {
          continue;
        }

        const fieldPath = path ? `${path}.${key}` : key;
        validateNoXSS(propValue, fieldPath, question);
      }
    }
    return;
  }

  // For other types (numbers, booleans, class instances, etc.), no validation needed
  return;
}

/**
 * Recursively sanitizes all string values in an object or array
 * This is used after validation passes to ensure clean data
 * Preserves data structure and types
 * 
 * @param value - The value to sanitize (can be any type)
 * @param question - The request's question field, which is kept unchanged
 * @returns Sanitized value with same structure
 */
function sanitizeValue(
  value: any,
  question?: QuestionField,
  budget: MarkupBudget = { left: XSS_MARKUP_BUDGET_CHARS },
): any {
  // Handle null and undefined
  if (value === null || value === undefined) {
    return value;
  }

  // Handle strings - sanitize
  if (typeof value === 'string') {
    return sanitizeString(value, budget);
  }

  // Handle primitive types (numbers, booleans, symbols, bigint) - return as-is
  if (
    typeof value !== 'object' ||
    value instanceof Buffer ||
    value instanceof Date ||
    value instanceof RegExp ||
    value instanceof Error
  ) {
    return value;
  }

  // Handle arrays - sanitize each element
  if (Array.isArray(value)) {
    return value.map((item) => sanitizeValue(item, question, budget));
  }

  // Handle plain objects - sanitize each property
  // Check for plain objects (not class instances, Buffers, Dates, etc.)
  if (Object.prototype.toString.call(value) === '[object Object]') {
    const sanitized: Record<string, any> = {};
    for (const key in value) {
      if (Object.prototype.hasOwnProperty.call(value, key)) {
        // See DROPPED_KEYS: copying a `__proto__` key would set the new object's prototype.
        if (DROPPED_KEYS.has(key)) continue;
        try {
          const propValue = value[key];
          
          // Skip a file multer already read; see above.
          if (
            propValue &&
            typeof propValue === 'object' &&
            propValue.buffer instanceof Buffer
          ) {
            // This is likely a multer file object - preserve it as-is
            sanitized[key] = propValue;
            continue;
          }

          // Kept as typed: stripping tags would silently change the question,
          // turning "[Summary of <id>]" into "[Summary of ]". See
          // findQuestionField for why this is safe.
          if (isQuestionField(value, key, question)) {
            sanitized[key] = propValue;
            continue;
          }

          sanitized[key] = sanitizeValue(propValue, question, budget);
        } catch (error) {
          if (error instanceof MarkupBudgetExceeded) throw error;
          // If sanitizing a property fails, keep the original value
          Logger.getInstance().warn('XSS sanitization failed for property', {
            key,
            error: error instanceof Error ? error.message : String(error),
          });
          sanitized[key] = value[key];
        }
      }
    }
    return sanitized;
  }

  // For other types (class instances, etc.), return as-is
  // This preserves file uploads, binary data, and other non-string types
  return value;
}

/**
 * XSS Sanitization Middleware
 * 
 * Sanitizes all string inputs in req.body, req.query, and req.params
 * This middleware is safe to use globally and won't break existing functionality.
 * 
 * It runs after body parsing but before route handlers, ensuring all user input
 * is sanitized before reaching controllers.
 */
export const xssSanitizationMiddleware = (
  req: Request,
  _res: Response,
  next: NextFunction,
  // Express never passes it. Where dashboards are not served, their addresses are treated as any unknown one.
  servesDashboards: boolean = DASHBOARDS_AVAILABLE,
): void => {
  try {
    // First, validate that no HTML/XSS content exists (reject if found)
    // This prevents HTML from being stored in the database
    
    if (req.path.startsWith('/api/v1/agents/') && (req.method === 'POST' || req.method === 'PUT')) {
      next();
      return;
    }

    if (req.path.startsWith('/api/v1/conversations/') && (req.method === 'POST' || req.method === 'PUT')) {
      next();
      return;
    }

    // The same free text as the conversation routes, which each of these calls with it: that route holds the length
    // limit. Checked here, code in a message was refused, and `5 > 3` reached the model as `5 &gt; 3`.
    if (req.method === 'POST' && OPENAI_CHAT_PATH.test(req.path)) {
      next();
      return;
    }

    if (
      (req.method === 'GET' || req.method === 'HEAD') &&
      !SERVER_PATH.test(req.path)
    ) {
      next();
      return;
    }

    // A pushed repository's files and manifest are source text (markup in it is not markup here: it is stored as a file and shown as text).
    // Python validates every path and checks each file's sha256. The repository's name is not exempt: it is sanitised like any other name.
    if (
      LOCAL_REPO_PUSH_PATH.test(req.path) &&
      (req.method === 'POST' || req.method === 'PUT')
    ) {
      next();
      return;
    }

    if (CODING_SESSION_PATH.test(req.path) && req.method === 'PUT') {
      next();
      return;
    }

    if (req.path.startsWith('/api/v1/connectors') && (req.method === 'POST' || req.method === 'PUT')) {
      next();
      return;
    }

    // Skills persist SKILL.md and resource files that routinely contain HTML/JS
    // samples (e.g. anthropics/skills pptx). Same exemption as agents.
    if (
      (req.path === '/api/v1/skills' || req.path.startsWith('/api/v1/skills/')) &&
      (req.method === 'POST' || req.method === 'PUT' || req.method === 'PATCH')
    ) {
      next();
      return;
    }

    // Worker-only agent-harness routes (worker credential or attempt token, never a
    // browser session) carry model and tool output verbatim into the journal; it is
    // rendered only through the sanitized projection. Mounted at
    // AGENT_HARNESS_INTERNAL_PREFIX (agent-harness/transport/internal-routes).
    if (
      req.path.startsWith('/api/v1/agent-harness/internal/') &&
      (req.method === 'POST' || req.method === 'PUT')
    ) {
      next();
      return;
    }

    // API Toolsets carry an OpenAPI spec, which must reach the parser byte for byte
    // (sanitizing turns YAML's `>` into `&gt;`), and credentials, which must not be
    // altered. Python validates every field; the web app renders them as React text.
    if (
      (req.path === '/api/v1/api-toolsets' ||
        req.path.startsWith('/api/v1/api-toolsets/')) &&
      (req.method === 'POST' || req.method === 'PUT')
    ) {
      next();
      return;
    }

    // A dashboard's definition is stored as it was written, and refused when it is not in the one spelling of its contract:
    // `<` in a title or a filter value must not become `&lt;`, and a refusal here would name the author's own words. A page
    // mark is sealed text that can look like an `on…=` handler. Every part is held to a schema, and shown as React text.
    if (
      servesDashboards &&
      DASHBOARD_BODY_PATH.test(req.path) &&
      (req.method === 'POST' || req.method === 'PUT')
    ) {
      next();
      return;
    }

    // A license file is checked against its signature, so it must arrive byte for byte (sanitizing turns the
    // `/` of its web address into `&#x2F;`). Only a file PipesHub signed is installed; its text is shown as React text.
    if (LICENSE_INSTALL_PATH.test(req.path) && req.method === 'POST') {
      next();
      return;
    }

    // An MCP server logo is a base64 data URL. The checks below misread it (its last segment
    // can look like an `on…=` handler) and their length cap is below the upload limit. Python
    // decodes it and keeps only a PNG it draws again, never the string sent.
    if (req.method === 'PUT' && MCP_LOGO_PATH.test(req.path)) {
      next();
      return;
    }

    const budget: MarkupBudget = { left: XSS_MARKUP_BUDGET_CHARS };
    // Validate request body
    if (req.body && typeof req.body === 'object' && !Array.isArray(req.body)) {
      // Skip if body is a Buffer (file upload)
      if (!(req.body instanceof Buffer)) {
        // A chat or search question made through MCP is passed through as
        // the web chat's is; every other body field is still checked.
        const question = findQuestionField(req);
        validateNoXSS(withNamesToCheck(req.path, req.body), 'body', question);
        // After validation passes, sanitize to ensure clean data
        req.body = keepNamesAsTyped(
          req.path,
          req.body,
          sanitizeValue(req.body, question, budget),
        );
      }
    }

    // Validate query parameters
    if (req.query && typeof req.query === 'object' && !Array.isArray(req.query)) {
      // The agents list only compares `search` with names, descriptions and tags: `<b>` or `onboarding=2026`
      // is a word that finds nothing, not a bad request. The dashboards list compares it with titles, which are
      // stored as they were typed, so `x > y` must arrive as typed too.
      const { search, ...others } = req.query;
      const freeSearch =
        search !== undefined &&
        (AGENTS_LIST_PATH.test(req.path) ||
          (servesDashboards && DASHBOARDS_LIST_PATH.test(req.path)));
      const checked = freeSearch ? others : req.query;
      validateNoXSS(withNamesToCheck(req.path, checked), 'query');
      // After validation passes, sanitize to ensure clean data
      req.query = {
        ...keepNamesAsTyped(
          req.path,
          checked,
          sanitizeValue(checked, undefined, budget) as typeof req.query,
        ),
        ...(freeSearch && { search }),
      };
    }

    // Validate route parameters
    if (req.params && typeof req.params === 'object' && !Array.isArray(req.params)) {
      validateNoXSS(req.params, 'params');
      // After validation passes, sanitize to ensure clean data
      req.params = sanitizeValue(
        req.params,
        undefined,
        budget,
      ) as typeof req.params;
    }

    // Continue to next middleware/route handler
    next();
  } catch (error) {
    // If it's a BadRequestError (our validation error), pass it to error handler
    if (error instanceof BadRequestError) {
      return next(error);
    }

    // A body that could not be checked, such as one nested deeper than the call stack, is refused, never let through.
    Logger.getInstance().error('XSS sanitization middleware error', {
      error: error instanceof Error ? error.message : String(error),
      stack: error instanceof Error ? error.stack : undefined,
      path: pathForLog(req),
      method: req.method,
    });

    next(new BadRequestError('The request could not be read. Check what you are sending and try again.'));
  }
};

