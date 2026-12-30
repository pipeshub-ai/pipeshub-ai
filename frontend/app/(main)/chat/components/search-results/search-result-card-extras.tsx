'use client';

export interface SearchResultCardExtrasProps {
  recordId: string;
  /** The search answer the result came in. */
  response?: unknown;
}

/** One more line under a search result. Builds plug in via config.ts; this one adds none. */
export function SearchResultCardExtras(_props: SearchResultCardExtrasProps) {
  return null;
}
