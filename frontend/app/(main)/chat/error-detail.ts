import { i18n } from '@/lib/i18n';

/**
 * An error answer's words with the provider's own reason after them (`errorDetail`: a rejected key, a used-up
 * budget), so the person sees what to fix and not only the code's general words. The words alone when there is
 * no reason. The reason is the provider's text as the server cleaned it (no links, keys or account ids), shown as
 * it is: a failed answer is plain text, not Markdown.
 */
export function withErrorDetail(words: string, detail: unknown): string {
  const reason = typeof detail === 'string' ? detail.trim() : '';
  if (!reason) return words;
  const line = i18n.t('chatStream.errorDetail', { detail: reason });
  return words ? `${words}\n\n${line}` : line;
}
