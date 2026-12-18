import { useEffect, useState } from 'react';
import { ChatApi } from '@/chat/api';
import type { PersonOption } from '@/chat/types';

/** The lookup needs two letters; an empty one lists the caller and recent people. */
export const MIN_QUERY = 2;
/** How long typing pauses before the people lookup runs. */
export const SEARCH_DEBOUNCE_MS = 250;

/** Which person field a list edits: who wrote the record, or who last changed it. */
export type PeopleRole = 'author' | 'editor';

/** `idle`: nothing is asked (the home view with nothing typed). */
export type PeopleStatus = 'idle' | 'loading' | 'ready' | 'error' | 'short';
const EMPTY_PEOPLE: PersonOption[] = [];

/**
 * The people lookup. A reply that arrives after a newer query started is dropped, so the list always matches what is
 * typed. One request per query: a failure is shown once and asked again only by `retry`, never by a re-render.
 */
export function usePeopleOptions(opts: {
  agentKey: string | null | undefined;
  query: string;
  role: PeopleRole;
  enabled: boolean;
}) {
  const { agentKey, query, role, enabled } = opts;
  // `forQuery` is the query the rows answer: rows of an older query are never offered for the one now typed.
  const [result, setResult] = useState<{ rows: PersonOption[]; forQuery: string }>({ rows: [], forQuery: '' });
  const [status, setStatus] = useState<PeopleStatus>('idle');
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    if (!enabled) {
      setStatus('idle');
      return undefined;
    }
    const q = query.trim();
    if (q.length > 0 && q.length < MIN_QUERY) {
      setResult({ rows: [], forQuery: q });
      setStatus('short');
      return undefined;
    }
    const controller = new AbortController();
    setStatus('loading');
    const run = () => {
      ChatApi.searchPeople({ q, agentKey, ...(role === 'editor' ? { role } : {}) }, controller.signal)
        .then((rows) => {
          if (controller.signal.aborted) return;
          setResult({ rows, forQuery: q });
          setStatus('ready');
        })
        .catch(() => {
          if (controller.signal.aborted) return;
          setResult({ rows: [], forQuery: q });
          setStatus('error');
        });
    };
    // The first list (an empty field) is asked for at once; typing waits for a pause.
    const timer = q === '' ? null : setTimeout(run, SEARCH_DEBOUNCE_MS);
    if (q === '') run();
    return () => {
      if (timer) clearTimeout(timer);
      controller.abort();
    };
  }, [agentKey, query, role, enabled, attempt]);

  const people = enabled && result.forQuery === query.trim() ? result.rows : EMPTY_PEOPLE;
  return { people, status, retry: () => setAttempt((n) => n + 1) };
}
