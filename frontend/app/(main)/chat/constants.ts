import type { QueryModeConfig } from './types';

/** Fired on `window` when the agents a person can use change outside the sidebar's list (for example one created from a chat): the list reloads. */
export const AGENTS_CHANGED_EVENT = 'pipeshub:agents-changed';

// ── LLM Model Metadata Maps ──────────────────────────────────────────

/**
 * Maps provider API key → human-readable display name.
 * Add new providers here as they become available.
 */
export const PROVIDER_FRIENDLY_NAMES: Record<string, string> = {
  openAI: 'OpenAI',
  anthropic: 'Anthropic',
  google: 'Google',
  gemini: 'Gemini',
  mistral: 'Mistral',
  meta: 'Meta',
  cohere: 'Cohere',
  groq: 'Groq',
  xai: 'xAI',
  fireworks: 'Fireworks',
  together: 'Together AI',
  bedrock: 'AWS Bedrock',
  vertexAI: 'Vertex AI',
  azureOpenAI: 'Azure OpenAI',
  azureAI: 'Azure AI',
  ollama: 'Ollama',
  openAICompatible: 'OpenAI Compatible',
  openRouter: 'OpenRouter',
  atlascloud: 'Atlas Cloud',
  lmStudio: 'LM Studio',
  litellmProxy: 'LiteLLM Proxy',
  voyage: 'Voyage AI',
  jinaAI: 'Jina AI',
  sentenceTransformers: 'Sentence Transformers',
  fastembed: 'FastEmbed',
};

/**
 * Fallback for provider keys not (yet) covered by PROVIDER_FRIENDLY_NAMES —
 * splits camelCase (e.g. "openAICompatible") into space-separated words so
 * the UI never renders a raw camelCase key.
 */
export function humanizeProviderKey(key: string): string {
  return key
    .replace(/([a-z0-9])([A-Z])/g, '$1 $2')
    .replace(/([A-Z]+)([A-Z][a-z])/g, '$1 $2')
    .replace(/^./, (c) => c.toUpperCase())
    .trim();
}

/**
 * Maps model name → short one-liner description shown under the model name.
 * Keyed by modelName (exact match from API).
 */
export const MODEL_DESCRIPTIONS: Record<string, string> = {
  'gpt-4o-mini': 'Fast and affordable GPT-4 class model for everyday tasks',
  'gpt-4o': 'Flagship multimodal model with vision and audio support',
  'gpt-5.4': 'Most capable OpenAI model with advanced reasoning',
  'gpt-5.5': 'Advanced conversational AI with strong reasoning and multimodal capabilities',
  'gpt-5-nano': 'Compact and fast model optimised for quick responses',
  'claude-3-5-sonnet-20241022': 'Balanced performance and intelligence from Anthropic',
  'claude-3-7-sonnet-20250219': "Anthropic's most intelligent model yet",
  'claude-opus-4-5': 'Context-aware multimodal AI with real-time memory and understanding',
  'gemini-1.5-pro': 'Long context multimodal reasoning from Google',
  'gemini-2.5-flash': 'Fast and efficient Gemini model with next-gen features',
  'mistral-large-latest': 'Mistral\'s top-tier reasoning and instruction-following model',
};


/**
 * Query mode configurations for the mode selector panel.
 *
 * Each mode references CSS variables defined in globals.css
 * (--mode-{id}-bg, --mode-{id}-fg, --mode-{id}-icon).
 *
 * Disabled modes are shown in the panel but cannot be selected.
 * Enable them here once backend support is added.
 */
export const QUERY_MODES: QueryModeConfig[] = [
  {
    id: 'agent',
    label: 'Agent',
    toolbarLabel: 'chat.queryModes.agent.toolbarLabel',
    description: 'Agent that can plan and use tools to complete complex tasks',
    icon: 'smart_toy',
    iconType: 'material',
    colors: {
      bg: 'var(--mode-agent-bg)',
      fg: 'var(--mode-agent-fg)',
      icon: 'var(--mode-agent-icon)',
      toggle: 'var(--mode-agent-toggle)',
    },
    enabled: true,
  },
  {
    id: 'chat',
    label: 'Internal search',
    toolbarLabel: 'chat.queryModes.chat.toolbarLabel',
    description: 'Search and reason across your internal knowledge base',
    icon: 'chat-star',
    iconType: 'component',
    colors: {
      bg: 'var(--mode-chat-bg)',
      fg: 'var(--mode-chat-fg)',
      icon: 'var(--mode-chat-icon)',
      toggle: 'var(--mode-chat-active-toggle)',
    },
    enabled: true,
  },
  {
    id: 'web-search',
    label: 'Web search',
    toolbarLabel: 'chat.queryModes.web-search.toolbarLabel',
    description: 'Live web search',
    icon: 'language',
    iconType: 'material',
    colors: {
      bg: 'var(--mode-web-search-bg)',
      fg: 'var(--mode-web-search-fg)',
      icon: 'var(--mode-web-search-icon)',
      toggle: 'var(--mode-web-search-toggle)',
    },
    enabled: true,
  },
];

/** Search mode colors (separate from query modes) */
export const SEARCH_MODE_COLORS = {
  bg: 'var(--mode-search-bg)',
  fg: 'var(--mode-search-fg)',
  icon: 'var(--mode-search-icon)',
} as const;

/**
 * Returns the QueryModeConfig for a given query mode ID.
 */
export function getQueryModeConfig(id: string): QueryModeConfig | undefined {
  return QUERY_MODES.find((m) => m.id === id);
}

/**
 * Hardcoded follow-up question sets for the "Ask More" feature.
 *
 * Each set contains 4–6 generic questions. At render time one set is
 * randomly selected and displayed in full beneath the last bot response.
 * The randomisation happens per new message pair so users see fresh
 * suggestions after every answer.
 *
 * TODO: Replace with an API-driven suggestion endpoint when available.
 */
export const ASK_MORE_QUESTION_SETS: string[][] = [
  // Set 1 — strategy & planning
  [
    'What are the key challenges and how are they being addressed',
    'Can you break down the main strategies involved',
    'What metrics or KPIs are used to measure success',
    'How does this compare to industry best practices',
    'What are the potential risks and mitigation plans',
    'Who are the main stakeholders and what are their roles',
  ],
  // Set 2 — deep-dive & analysis
  [
    'Can you provide more details on the implementation process',
    'What tools or technologies are being used',
    'How has this evolved over the past few years',
    'What are the most common pain points teams face',
    'Are there any case studies or examples to reference',
  ],
  // Set 3 — operational focus
  [
    'How is the team structured to support this',
    'What does the onboarding process look like',
    'How are decisions prioritized and communicated',
    'What feedback mechanisms are in place',
  ],
  // Set 4 — growth & impact
  [
    'What growth opportunities have been identified',
    'How does this impact the overall business goals',
    'What integrations or partnerships are involved',
    'Can you summarize the key takeaways',
    'What would a roadmap for the next quarter look like',
    'How are results reported to leadership',
  ],
  // Set 5 — exploration & context
  [
    'What background context is important to understand this',
    'How does this relate to other ongoing initiatives',
    'What are the short-term vs long-term priorities',
    'Are there any dependencies or blockers to be aware of',
    'What lessons have been learned so far',
  ],
];

/** Maximum number of visible chats in the sidebar. */
export const MAX_VISIBLE_CHATS = 10;

/** Page size for the initial sidebar conversations fetch (page 1). */
export const SIDEBAR_CONVERSATIONS_PAGE_SIZE = 10;

/** Unpinned chats Your chats shows in the chat rail before More; its pinned chats all show, above them. */
export const RAIL_UNPINNED_ROWS = 5;

/** Unpinned chats the shared list (Group chats) shows in the chat rail before More; its pinned chats all show, above them. */
export const RAIL_SHARED_UNPINNED_ROWS = 3;

/** Number of conversations fetched per page in the More Chats infinite scroll panel. */
export const MORE_CHATS_PAGE_SIZE = 20;

/**
 * Page size for GET /api/v1/projects/:id/conversations in the project-scoped sidebar: each section reads one page and
 * shows its first RAIL_SHARED_UNPINNED_ROWS or RAIL_UNPINNED_ROWS, as the main rail does; More opens the rest.
 */
export const SIDEBAR_PROJECT_CONVERSATIONS_PAGE_SIZE = 10;

/** `/chat/?projectId=…&onlyMe=1`: the new chat the + on a project's Your chats starts, which only its author can see. */
export const ONLY_ME_PARAM = 'onlyMe';

/** Page size for the initial agent sidebar conversations fetch (page 1). */
export const SIDEBAR_AGENT_CONVERSATIONS_PAGE_SIZE = 10;

/** A rail's lists loaded this recently show as they are when it mounts again or the window comes back into focus. */
export const SIDEBAR_LISTS_STALE_MS = 30_000;

/** Page size for GET /api/v1/agents/:id/conversations in the More panel (infinite scroll). */
export const AGENT_CONVERSATIONS_PAGE_SIZE = 20;

/** Number of messages fetched per page when loading a conversation (initial load and
 *  "load older messages" infinite scroll). Must match the backend's default limit. */
export const CONVERSATION_MESSAGES_PAGE_SIZE = 20;

/** The most messages the server gives at a time: what a jump far back asks for. */
export const CONVERSATION_MESSAGES_PAGE_MAX = 100;

/**
 * Shared content column for message body and composer. The message *scroll*
 * stays full-pane width (scrollbar on the pane edge); only the inner content
 * and the composer use this style so their edges match.
 */
export const CHAT_CONTENT_MAX_WIDTH = '800px';

export function chatContentColumnStyle(): {
  maxWidth: string;
  width: string;
  minWidth: number;
  boxSizing: 'border-box';
  paddingLeft: string;
  paddingRight: string;
} {
  // Always pad: a pane narrower than the max (tablet, split pane) still gets a gutter.
  // The max grows by the padding so the text column stays CHAT_CONTENT_MAX_WIDTH wide.
  return {
    maxWidth: `calc(${CHAT_CONTENT_MAX_WIDTH} + 2 * var(--space-4))`,
    width: '100%',
    minWidth: 0,
    boxSizing: 'border-box',
    paddingLeft: 'var(--space-4)',
    paddingRight: 'var(--space-4)',
  };
}

/**
 * The conversation's own column: the composer's edges and gutter, 16px narrower each side, so answers and questions
 * read at 768px inside an 800px composer, as the design sets them.
 */
export function chatMessageColumnStyle(): ReturnType<typeof chatContentColumnStyle> {
  return { ...chatContentColumnStyle(), maxWidth: CHAT_CONTENT_MAX_WIDTH };
}

// ── Paste-to-attachment (large clipboard text) ──────────────────────────
// Mirrors ChatGPT/Claude's "large paste becomes an attachment" behavior —
// see `utils/paste-attachment.ts` for the detection/conversion logic.

/** A paste longer than this many characters is converted to a text attachment. */
export const CHAT_PASTE_CHARACTER_THRESHOLD = 5000;

/** A paste with more lines than this is converted to a text attachment,
 *  even if it is under the character threshold (e.g. a long list). */
export const CHAT_PASTE_LINE_THRESHOLD = 10;

/** Maximum bytes kept from a single paste; longer content is truncated with a notice. */
export const CHAT_PASTE_MAX_SIZE_BYTES = 128 * 1024;

/** Filename prefix for synthetic pasted-text attachments (`<prefix><timestamp>.txt`). */
export const CHAT_PASTE_FILENAME_PREFIX = 'pasted-text-';

/**
 * Chat column width in the desktop split pane: at most 60% of the viewport, so a
 * width saved on a wider screen never squeezes the preview to nothing.
 */
/** The narrowest the chat gets beside a pane that shares its row (a file preview, the right column). */
export const CHAT_MIN_WIDTH_PX = 280;

export function clampSplitWidth(saved: number, viewport: number): number {
  return Math.min(saved, viewport * 0.6);
}
