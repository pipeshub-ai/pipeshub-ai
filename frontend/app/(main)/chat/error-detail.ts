import { i18n } from '@/lib/i18n';

/** Markdown's own characters, so a provider's reason renders as the plain text it is. */
const MARKDOWN_SPECIALS = /[\\`*_[\]<>|~#]/g;

/**
 * An error answer's words with the provider's own reason after them (`errorDetail`: a rejected key, a used-up
 * budget), so the person sees what to fix and not only the code's general words. The words alone when there is
 * no reason.
 */
export function withErrorDetail(words: string, detail: unknown): string {
  const reason = typeof detail === 'string' ? detail.trim() : '';
  if (!reason) return words;
  const line = i18n.t('chatStream.errorDetail', { detail: reason.replace(MARKDOWN_SPECIALS, '\\$&') });
  return words ? `${words}\n\n${line}` : line;
}
