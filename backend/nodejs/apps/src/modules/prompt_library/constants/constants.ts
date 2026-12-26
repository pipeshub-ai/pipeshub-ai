export const PROMPT_TITLE_MAX_LENGTH = 120;
/** Well under what a chat message accepts, so a saved prompt can always be sent. */
export const PROMPT_CONTENT_MAX_LENGTH = 10_000;
export const PROMPT_SEARCH_MAX_LENGTH = 200;
export const PROMPT_PAGE_LIMIT_DEFAULT = 20;
export const PROMPT_PAGE_LIMIT_MAX = 100;
export const PROMPT_VISIBILITY_VALUES = ['private', 'org'] as const;
export const PROMPT_LIST_SCOPES = ['mine', 'org'] as const;
