// ============================================================
// Web Search Configuration — Types
// ============================================================

export type WebSearchProviderType =
  | 'duckduckgo'
  | 'serper'
  | 'tavily'
  | 'exa'
  | 'context'
  | 'brave'
  | 'searxng'
  | 'firecrawl'
  | 'crawl4ai'
  | 'keenable';

export const DUCKDUCKGO_PROVIDER_ID: WebSearchProviderType = 'duckduckgo';

// ── API response shapes ──────────────────────────────────────

export interface ConfiguredWebSearchProvider {
  providerKey: string;
  provider: string;
  configuration: Record<string, string>;
  isDefault: boolean;
}

/** The most images the server reads from one page (`MAX_IMAGES_PER_PAGE`). */
export const MAX_IMAGES_PER_PAGE = 50;

export interface WebSearchSettings {
  includeImages: boolean;
  maxImages: number;
}

export interface WebSearchConfigData {
  providers: ConfiguredWebSearchProvider[];
  /** A provider that can search is the default. Left out when the settings could not be read. */
  configured?: boolean;
  /** False when an admin switched web search off; the providers stay stored. Missing means on. */
  enabled?: boolean;
  /** Left out when the settings could not be read: a default would then be editable and saved over the stored value. */
  settings?: WebSearchSettings;
  inherited?: boolean;
}

// ── Web search provider usage (agent check) ─────────────────

export interface WebSearchProviderAgentUsage {
  name: string;
  _key: string;
  creatorName: string | null;
}

// ── API request payloads ─────────────────────────────────────

export interface WebSearchProviderData {
  provider: string;
  configuration: Record<string, string>;
  isDefault?: boolean;
}

// ── Panel state ──────────────────────────────────────────────

export type ConfigurableProvider = Exclude<WebSearchProviderType, 'duckduckgo'>;

// ── Per-provider display metadata ────────────────────────────

/** One setting a provider's form asks for. `apiKey` is the only secret, masked once saved. */
export interface WebSearchProviderField {
  key: 'apiKey' | 'baseUrl';
  label: string;
  placeholder: string;
  required: boolean;
  helperText?: string;
}

export interface WebSearchProviderMeta {
  type: WebSearchProviderType;
  label: string;
  /** i18n key of the one-line description under the label. */
  descriptionKey: string;
  icon: string;
  iconType: 'material' | 'image';
  configurable: boolean;
  docUrl: string;
  /** False for a provider that only reads pages: it backs up page reading and is never the default. */
  searches: boolean;
  /** i18n key of a caution shown under the description. */
  warningKey?: string;
  fields: WebSearchProviderField[];
}

function apiKeyField(label: string, url: string, required = true): WebSearchProviderField {
  return {
    key: 'apiKey',
    label: 'API Key',
    placeholder: `Enter your ${label} API key`,
    required,
    helperText: `Get your API key from ${url}`,
  };
}

export const WEB_SEARCH_PROVIDER_META: WebSearchProviderMeta[] = [
  {
    type: 'duckduckgo',
    label: 'DuckDuckGo',
    descriptionKey: 'workspace.webSearch.providerDescriptions.duckduckgo',
    icon: '/icons/web-search/duckduckgo.svg',
    iconType: 'image',
    configurable: false,
    docUrl: 'https://duckduckgo.com/about',
    searches: true,
    warningKey: 'workspace.webSearch.duckduckgoWarning',
    fields: [],
  },
  {
    type: 'serper',
    label: 'Serper',
    descriptionKey: 'workspace.webSearch.providerDescriptions.serper',
    icon: '/icons/web-search/serper.svg',
    iconType: 'image',
    configurable: true,
    docUrl: 'https://serper.dev/docs',
    searches: true,
    fields: [apiKeyField('Serper', 'https://serper.dev')],
  },
  {
    type: 'tavily',
    label: 'Tavily',
    descriptionKey: 'workspace.webSearch.providerDescriptions.tavily',
    icon: '/icons/web-search/tavily.svg',
    iconType: 'image',
    configurable: true,
    docUrl: 'https://docs.tavily.com',
    searches: true,
    fields: [apiKeyField('Tavily', 'https://tavily.com')],
  },
  {
    type: 'exa',
    label: 'Exa',
    descriptionKey: 'workspace.webSearch.providerDescriptions.exa',
    icon: '/icons/web-search/exa.svg',
    iconType: 'image',
    configurable: true,
    docUrl: 'https://docs.exa.ai',
    searches: true,
    fields: [apiKeyField('Exa', 'https://dashboard.exa.ai/api-keys')],
  },
  {
    type: 'context',
    label: 'Context.dev',
    descriptionKey: 'workspace.webSearch.providerDescriptions.context',
    icon: 'travel_explore',
    iconType: 'material',
    configurable: true,
    docUrl: 'https://docs.context.dev/api-reference/web-scraping/search',
    searches: true,
    fields: [apiKeyField('Context.dev', 'https://www.context.dev/dashboard/api-keys')],
  },
  {
    type: 'brave',
    label: 'Brave Search',
    descriptionKey: 'workspace.webSearch.providerDescriptions.brave',
    icon: 'travel_explore',
    iconType: 'material',
    configurable: true,
    docUrl: 'https://api-dashboard.search.brave.com/app/documentation',
    searches: true,
    fields: [apiKeyField('Brave Search', 'https://api-dashboard.search.brave.com')],
  },
  {
    type: 'searxng',
    label: 'SearXNG',
    descriptionKey: 'workspace.webSearch.providerDescriptions.searxng',
    icon: 'dns',
    iconType: 'material',
    configurable: true,
    docUrl: 'https://docs.searxng.org',
    searches: true,
    fields: [
      {
        key: 'baseUrl',
        label: 'Server URL',
        placeholder: 'http://searxng:8080',
        required: true,
        helperText: 'Its settings.yml must list json under search.formats.',
      },
    ],
  },
  {
    type: 'firecrawl',
    label: 'Firecrawl',
    descriptionKey: 'workspace.webSearch.providerDescriptions.firecrawl',
    icon: 'local_fire_department',
    iconType: 'material',
    configurable: true,
    docUrl: 'https://docs.firecrawl.dev',
    searches: true,
    fields: [
      {
        key: 'baseUrl',
        label: 'Server URL',
        placeholder: 'https://api.firecrawl.dev',
        required: false,
        helperText: 'Leave empty for Firecrawl Cloud; set it for a self-hosted server.',
      },
      apiKeyField('Firecrawl', 'https://www.firecrawl.dev/app/api-keys', false),
    ],
  },
  {
    type: 'keenable',
    label: 'Keenable',
    descriptionKey: 'workspace.webSearch.providerDescriptions.keenable',
    icon: 'travel_explore',
    iconType: 'material',
    configurable: true,
    docUrl: 'https://keenable.ai',
    searches: true,
    fields: [apiKeyField('Keenable', 'https://keenable.ai', false)],
  },
  {
    type: 'crawl4ai',
    label: 'Crawl4AI',
    descriptionKey: 'workspace.webSearch.providerDescriptions.crawl4ai',
    icon: 'article',
    iconType: 'material',
    configurable: true,
    docUrl: 'https://docs.crawl4ai.com',
    searches: false,
    fields: [
      {
        key: 'baseUrl',
        label: 'Server URL',
        placeholder: 'http://crawl4ai:11235',
        required: true,
        helperText: 'Version 0.9.4 or later.',
      },
      {
        key: 'apiKey',
        label: 'API Token',
        placeholder: 'Enter the server token',
        required: false,
        helperText: 'The token the server was started with, if any.',
      },
    ],
  },
];

export const ALL_WEB_SEARCH_PROVIDER_TYPES: WebSearchProviderType[] = WEB_SEARCH_PROVIDER_META.map((m) => m.type);

/** The label of the provider marked default, or null when none is (web search is then off). */
export function defaultProviderLabel(
  providers: Pick<ConfiguredWebSearchProvider, 'provider' | 'isDefault'>[],
): string | null {
  const type = providers.find((p) => p.isDefault)?.provider;
  if (!type) return null;
  return WEB_SEARCH_PROVIDER_META.find((m) => m.type === type)?.label ?? type;
}
