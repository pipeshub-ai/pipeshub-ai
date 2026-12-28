export const storageTypes = {
  LOCAL: 'local',
  S3: 's3',
  GCP: 'gcp',
  AZURE_BLOB: 'azureBlob',
  GCS: 'gcs',
};

export const authTypes = {
  AZURE_AD: 'azureAd',
  SSO: 'sso',
  GOOGLE: 'google',
  MICROSOFT: 'microsoft',
};

export const keyValueStoreTypes = {
  REDIS: 'redis',
};

export const googleWorkspaceTypes = {
  INDIVIDUAL: 'individual',
  BUSINESS: 'business',
};

export const googleWorkspaceServiceTypes = {
  GOOGLE_DRIVE: 'googleDrive',
  GOOGLE_DOCS: 'googleDocs',
  GOOGLE_SHEETS: 'googleSheets',
  GOOGLE_SLIDES: 'googleSlides',
  GOOGLE_CALENDAR: 'googleCalendar',
  GOOGLE_CONTACTS: 'googleContacts',
  GOOGLE_MAIL: 'gmail',
};

/**
 * KV buckets under `/services/aiModels`. Order is part of the invalid-type
 * error string the admin API returns.
 */
export const AI_MODEL_TYPES = [
  'llm',
  'embedding',
  'ocr',
  'slm',
  'reasoning',
  'multiModal',
  'imageGeneration',
  'tts',
  'stt',
  'decision',
] as const;

export type AIModelType = (typeof AI_MODEL_TYPES)[number];

/**
 * The types the AI service can health-check. Adding, batch-adding and updating
 * a model save it only after its check passes, so those accept only these types.
 */
export const HEALTH_CHECKED_MODEL_TYPES = [
  'llm',
  'embedding',
  'imageGeneration',
  'tts',
  'stt',
  'decision',
] as const satisfies readonly AIModelType[];

export function isAIModelType(value: string): value is AIModelType {
  return (AI_MODEL_TYPES as readonly string[]).includes(value);
}

export const aiModelsTypes = {
  OCR: 'ocr',
  EMBEDDING: 'embedding',
  SLM: 'slm',
  REASONING: 'reasoning',
  LLM: 'llm',
  MULTI_MODAL: 'multiModal',
  IMAGE_GENERATION: 'imageGeneration',
  TTS: 'tts',
  STT: 'stt',
  DECISION: 'decision',
} as const;

/**
 * Named model roles. Each key maps to a role that can be independently
 * assigned to a configured model via PUT /ai-models/roles.
 * When a role is not assigned, services fall back to the isDefault model.
 */
export const MODEL_ROLES = {
  INDEXING: 'indexing',
} as const;

export const dbTypes = {
  MONGO_DB: 'mongodb',
  ARANGO_DB: 'arangodb',
};

export const aiModelRoute = `api/v1/configurationManager/internal/aiModelsConfig`;

export interface AIServiceResponse {
  statusCode: number;
  data?: any;
  msg?: string;
}

// Platform feature flags (maintainable list)
export interface PlatformFeatureFlagDef {
  key: string;
  label: string;
  description?: string;
  defaultEnabled?: boolean;
  /**
   * When true, the flag is still honoured by backend code and seeded with its
   * default in the key-value store, but it is NOT returned by
   * GET /platform/feature-flags/available and therefore never appears in the
   * Labs UI. Use for legacy / internal-only flags we don't want users to toggle.
   */
  hidden?: boolean;
  /**
   * The release default before this one, when it changed (UX1). Settings saved
   * before overrides were recorded stored every flag, so a stored previous
   * default may not be a choice: it is kept, and the admin is asked once.
   */
  previousDefault?: boolean;
  /**
   * When true, Labs keeps the flag off the main list and shows it only after
   * the admin opens "Show advanced feature flags".
   */
  advanced?: boolean;
  /**
   * A switch of the agent harness (ADR-OPS-06): while the install's harness switch
   * (AGENT_HARNESS_WORKER_ENABLED) is off, Labs neither lists nor saves it and the
   * effective flags leave it out, as a release without the harness.
   */
  requiresAgentHarness?: boolean;
  /** Labs marks it **Beta**: a feature still in beta, whether or not it is the agent harness's. */
  beta?: boolean;
  /**
   * Why the feature cannot be used when the documents live in PostgreSQL
   * (`DOC_STORE=postgres`), as shown in Labs; the flag is then off and locked.
   */
  unavailableOnPostgres?: string;
}

export const PLATFORM_FEATURE_FLAGS: PlatformFeatureFlagDef[] = [
  {
    key: 'ENABLE_AGENT_HARNESS',
    label: 'Agent harness',
    description:
      "Run agent chats on the agent harness: answers survive a reload or a restart, show their steps and plan as they work, can ask before they write, and offer suggested next questions. The default chat's Agent mode runs on it, and people a conversation is shared with for editing can send messages in it. Turn off to send every new chat to the standard path; chats already running finish where they are.",
    // Off by default (BETA, 2026-11-20): the harness is in beta, so an admin turns it on for the org. On by default
    // from DUR3 until then; an org that never saved a choice follows the new default and is off after the upgrade.
    defaultEnabled: false,
    previousDefault: true,
    requiresAgentHarness: true,
    beta: true,
  },
  {
    key: 'ENABLE_BETA_CONNECTORS',
    label: 'Enable Beta Connectors',
    description: 'Allow usage of beta connector integrations that may be unstable.',
    defaultEnabled: false,
    hidden: true,
  },
  {
    key: 'ENABLE_MCP',
    label: 'Enable MCP Servers',
    description:
      'Allow agents to use MCP (Model Context Protocol) servers and show MCP server management in the UI. Disable to hide MCP everywhere and stop agents from loading MCP tools.',
    defaultEnabled: true,
  },
  {
    key: 'ENABLE_API_TOOLSETS',
    label: 'Enable API actions',
    description:
      'Allow admins to add actions from the OpenAPI spec of an internal REST API, and agents to call them. Disable to hide API actions everywhere and stop agents from loading them.',
    defaultEnabled: false,
  },
  {
    key: 'ENABLE_ACTIONS',
    label: 'Enable Actions',
    description:
      'Allow agents to use toolset actions (connector integrations like Slack, Jira, etc.) and show Actions management in the UI. Disable to hide Actions everywhere and stop agents from loading toolset tools.',
    defaultEnabled: true,
  },
  {
    key: 'ENABLE_VECTOR_STORE_REBUILD',
    label: 'Enable Vector Store Rebuild',
    description:
      'Allow admins to clean up (delete all embeddings) and reindex the vector store from the Connectors page. Disable to hide these actions.',
    defaultEnabled: false,
    advanced: true,
  },
  {
    key: 'ENABLE_PROJECTS',
    label: 'Enable Projects',
    description:
      'Organize conversations, files, and instructions into dedicated project workspaces. Disable to hide Projects from the chat sidebar and workspace.',
    defaultEnabled: false,
  },
  {
    key: 'ENABLE_OPENAI_COMPATIBLE_API',
    label: 'Enable OpenAI-compatible API',
    description:
      'Let people use PipesHub from tools that speak the OpenAI API (chat completions, responses, files, vector stores and projects under /api/v1/openai) with their own access token. Disable to reject every request there. The model list at /v1/models is not affected.',
    defaultEnabled: true,
  },
  {
    key: 'ENABLE_REASONING_EFFORT_CHOICE',
    label: 'Let People Choose Reasoning Effort',
    description:
      'Show the reasoning effort picker in chat, so people can ask a model to think less or more. Disable to hide the picker and ignore the reasoning effort a chat request sends; answers then use the effort of the agent or the model.',
    defaultEnabled: true,
  },
  {
    key: 'ENABLE_CHAT_COMPARE',
    label: 'Enable Compare Models in Chat',
    description:
      'Let users send one question to two configured models at once and choose the better answer. Disable to hide Compare models in chat and reject its requests.',
    defaultEnabled: false,
    beta: true,
    unavailableOnPostgres:
      'Not available yet when PipesHub stores its data in PostgreSQL.',
  },
  {
    key: 'ENABLE_CODING_SESSIONS',
    label: 'Enable Coding Sessions',
    description:
      "Let people upload their own Claude Code sessions with the PipesHub plugin and find them in search and chat. Each person's sessions go to a collection only they can open. Disable to reject new uploads; sessions already uploaded are kept.",
    defaultEnabled: false,
    beta: true,
  },
  {
    key: 'ENABLE_PROMPT_LIBRARY',
    label: 'Enable Prompt Library',
    description:
      'Let people save prompts and use them again from the chat box, and let admins publish their own to the organization. Disable to hide the prompt library button and reject its requests; saved prompts are kept.',
    defaultEnabled: false,
    beta: true,
  },
  {
    key: 'ENABLE_SKILLS',
    label: 'Enable Skills',
    description:
      'Allow users to create, import and manage Skills (SKILL.md packages) and let agents load them. Disable to hide Skills everywhere and stop agents from loading skill tools.',
    defaultEnabled: true,
  },
  {
    key: 'ENABLE_SOFT_DELETE',
    label: 'Move Deleted Records to the Trash',
    description:
      'When a connector sync finds an item deleted at the source, move its record to the trash instead of removing it straight away. It disappears from search, chat and lists at once, but the record, its search data and its sharing are kept, and it comes back when the source has it again. Deleting from a collection is always permanent. Every two weeks a cleanup permanently removes records that have been in the trash for at least 14 days; this cannot be undone. Disable to remove such records immediately; records already in the trash are still removed on that schedule.',
    defaultEnabled: true,
    advanced: true,
  },
  {
    key: 'ENABLE_NAMED_ENTITY_EXTRACTION',
    label: 'Extract Named Entities',
    description:
      'During indexing, extract typed named entities (people, organizations, dates, amounts) and store them for search filters and agent tools. Disable to skip extraction and remove mention links from records indexed while this is off. Always on when the deployment sets HIGH_ACCURACY_MODE=true.',
    defaultEnabled: false,
    advanced: true,
  },
  {
    key: 'ENABLE_CLASSIFY_ON_FIRST_USE',
    label: 'Classify Records When First Used',
    description:
      'Make records searchable without classifying them, and classify a record (summary, categories, topics, departments) the first time a search returns it. Saves the classification model calls for records nobody searches for; until then a record has no summary and does not match category or department filters. Disable to classify every record right after it is indexed; records already waiting then stay unclassified until they are reindexed.',
    defaultEnabled: false,
    advanced: true,
  },
  {
    key: 'KNOWLEDGE_GRAPH_TOOLS',
    label: 'Knowledge Graph Entity Tools',
    description:
      "Let agents look up the knowledge graph's entities (departments, topics, record groups, record titles) and list or search the records connected to one, and tell them how in their instructions. Disable to remove these tools and that guidance; agents still search, browse and read records.",
    defaultEnabled: true,
    advanced: true,
  },
  {
    key: 'KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES',
    label: 'People and Companies in the Knowledge Graph',
    description:
      'Let the knowledge graph entity tools also find colleagues and companies (and, with Extract Named Entities on, the organizations, products and places named in documents), and the records connected to them. Disable to limit those tools to departments, topics, record groups and record titles. Needs Knowledge Graph Entity Tools.',
    defaultEnabled: true,
    advanced: true,
  },
  {
    key: 'KNOWLEDGE_GRAPH_RECORD_QUERY',
    label: 'Exact Record Queries in the Knowledge Graph',
    description:
      'Let agents filter, count, total and group records exactly (for example by status, priority, dates, amount, person or organisation) with one tool that reads every record the user may open, instead of counting search results. Needs Knowledge Graph Entity Tools.',
    defaultEnabled: true,
    advanced: true,
  },
  {
    key: 'ENABLE_SEARCH_RERANK',
    label: 'Rerank Search Results',
    description:
      'Before search results reach a chat, an agent or a caller of the search API (which the MCP server uses), send the top passages (with the question) to the reranking service configured for this deployment (RERANKER_URL and RERANKER_MODEL) and use the order it returns. The passages leave PipesHub for that service. The number of results does not change, and if the service fails or is slow the usual order is kept. Where the deployment gives agent harness runs the earlier conversations of their person (HARNESS_MEMORY_PACKET), the recall_memories tool also sends the matching passages of those conversations, with the question. Does nothing when no reranking service is configured, and never applies in a Private AI mode.',
    defaultEnabled: false,
    advanced: true,
  },
  {
    key: 'ENABLE_ARTIFACT_WRITE',
    label: 'Store Content Revisions as Files',
    description:
      "While indexing, also store each new version of a record's processed content as a set of files (blocks, text, images, metadata) beside the stored record. Search and chat read them only when Read Content Revisions from Files is on; it uses extra storage. Disable to stop writing them; files already written are kept until the record is deleted.",
    defaultEnabled: false,
    advanced: true,
  },
  {
    key: 'ENABLE_ARTIFACT_READ_SHADOW',
    label: 'Compare Content Revision Files on Read',
    description:
      'When chat, agents and the code graph read a record, also read its content revision files and compare them with the stored record. Answers still come from the stored record; differences are counted in metrics and logged without content. Adds storage reads. Needs Store Content Revisions as Files. Ignored while Read Content Revisions from Files is on.',
    defaultEnabled: false,
    advanced: true,
  },
  {
    key: 'ENABLE_ARTIFACT_READ',
    label: 'Read Content Revisions from Files',
    description:
      'When chat, agents and the code graph read a record, read its content revision files instead of the stored record. A record without files, or whose files cannot be read or fail their checks, is read from the stored record as before. Needs Store Content Revisions as Files. Disable to read only the stored record.',
    defaultEnabled: false,
    advanced: true,
  },
  {
    key: 'ENABLE_USER_CONTEXT',
    label: 'Send User & Organization Context to Agents',
    description:
      "Include the current user's name, email, and organization name in the default assistant and Universal Agent system prompts. When disabled, those agents rely solely on tools, actions, and knowledge sources without knowing who is asking. Agent Builder agents have a separate per-agent toggle.",
    defaultEnabled: true,
    advanced: true,
  },
  {
    key: 'ENABLE_SCHEDULED_RUNS',
    label: 'Scheduled and Triggered Agent Runs (Experimental)',
    description:
      'Let people run an agent on a schedule (for example every Monday at 9:00), once at a later time, or when a webhook or a connector event arrives. Each run acts as the person who created the schedule, with their access checked again every time; a run that needs an approval waits for them until its deadline. Runs use the agent harness where it is on for the organization and standard chat otherwise; a cost cap per run applies only on the agent harness.',
    defaultEnabled: false,
    beta: true,
  },
  {
    key: 'ENABLE_KNOWLEDGE_PUBLICATIONS',
    label: 'Knowledge Publications (Experimental)',
    description:
      'Let owners of a knowledge base or record group publish it to chosen people, teams or the whole organization, for answers only or with full access, until an expiry. Searches and agents then use what is published to the reader as well as what the reader can open; content published for answers only can be quoted in an answer but never opened, downloaded or shared beyond the audience. Service-account agents then answer each caller only from what that caller can read or was published to them.',
    defaultEnabled: false,
    requiresAgentHarness: true,
    beta: true,
  },
  {
    key: 'ENABLE_RECORD_PREVIEW_CACHE',
    label: 'Reuse Record Previews in the Browser',
    description:
      "Keep a previewed record's content in the browser tab's memory (never on disk) so jumping between citations of one record, or reopening it, does not stream the file again. Access is checked on every open and nothing outlives the session. Disable to fetch the content again on every open.",
    defaultEnabled: true,
    advanced: true,
  },
  {
    key: 'ENABLE_KH_SCOPE_LISTING',
    label: 'All Records Cache',
    description:
      'Store, for each connector, who can see which of its records and how they sort, refreshed after every sync, and build the All Records page from that instead of working out access on every request. The page shows the same records either way. The page is built the usual way for a connector that is syncing or cannot use the cache (permissions set on whole groups, items in several places), and for a search, a filter other than source or connector, or sorting by size or type. Neo4j only. Disable to always build the page on each request.',
    defaultEnabled: false,
  },
  {
    key: 'ENABLE_KH_EXACT_TOTALS',
    label: 'Exact Totals in All Records',
    description:
      'Show the exact number of items in every All Records list, search and filter. The items appear first; the exact number of a very long list can follow a few seconds later. While off, a list with more than 10,000 items can show a lower number instead, such as "at least 10,000". The items listed are the same either way. PostgreSQL only.',
    defaultEnabled: false,
  },
  {
    key: 'ENABLE_KNOWLEDGE_GRAPH_VIEW',
    label: 'Knowledge Graph',
    description:
      'Show the Knowledge graph page: explore apps, records, topics, categories, departments, named entities and people as connected nodes, next to the code graph. Each person sees only what they already have permission to open, admins included. While off, neither graph is shown.',
    defaultEnabled: false,
    beta: true,
  },
  {
    key: 'ENABLE_DASHBOARDS',
    label: 'Dashboards',
    description:
      'Let people keep dashboards: numbers, charts and lists of records, counted each time for whoever is looking, from what they can already open. Needs Exact Record Queries in the Knowledge Graph.',
    defaultEnabled: false,
    // Not listed in Labs until a dashboard can be made in the product.
    hidden: true,
    beta: true,
  },
  {
    key: 'ENABLE_CUSTOM_SOURCES',
    label: 'Custom sources',
    description:
      'Accept content that your own programs push to a custom source, each with a credential that works for that source only. Disable to refuse every push.',
    defaultEnabled: false,
    beta: true,
  },
];

/** The Labs flags that exist only with the agent harness switched on (ADR-OPS-06). */
export const AGENT_HARNESS_LABS_FLAGS: readonly string[] =
  PLATFORM_FEATURE_FLAGS.filter(
    (flag) => flag.requiresAgentHarness === true,
  ).map((flag) => flag.key);
