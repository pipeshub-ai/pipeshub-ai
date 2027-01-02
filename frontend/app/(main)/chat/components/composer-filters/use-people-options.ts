import { useEffect, useState } from 'react';
import { ChatApi } from '@/chat/api';
import type { PersonOption } from '@/chat/types';
import type { Listed } from '@/lib/api/sources-left-out';

/** The lookup needs two letters; an empty one lists the caller and recent people. */
export const MIN_QUERY = 2;
/** How long typing pauses before the people lookup runs. */
export const SEARCH_DEBOUNCE_MS = 250;

/** Which person field a list edits: who wrote the record, or who last changed it. */
export type PeopleRole = 'author' | 'editor';

/** `idle`: nothing is asked (the home view with nothing typed). */
export type PeopleStatus = 'idle' | 'loading' | 'ready' | 'error' | 'short';
/** How many people each group of hits shows on the home view; "Show all" leads into the kind's own view. */
export const HIT_LIMIT = 3;
const EMPTY_PEOPLE: Listed<PersonOption> = [];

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
  // `forQuery`, `forRole` and `forAgentKey` are what the rows answer: rows of an older query, of the other field, or of
  // another agent are never offered for the one now asked.
  const [result, setResult] = useState<{
    rows: Listed<PersonOption>;
    forQuery: string;
    forRole: PeopleRole;
    forAgentKey: string | null | undefined;
  }>({ rows: [], forQuery: '', forRole: role, forAgentKey: agentKey });
  const [status, setStatus] = useState<PeopleStatus>('idle');
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    if (!enabled) {
      setStatus('idle');
      return undefined;
    }
    const q = query.trim();
    if (q.length > 0 && q.length < MIN_QUERY) {
      setResult({ rows: [], forQuery: q, forRole: role, forAgentKey: agentKey });
      setStatus('short');
      return undefined;
    }
    const controller = new AbortController();
    setStatus('loading');
    const run = () => {
      ChatApi.searchPeople({ q, agentKey, ...(role === 'editor' ? { role } : {}) }, controller.signal)
        .then((rows) => {
          if (controller.signal.aborted) return;
          setResult({ rows, forQuery: q, forRole: role, forAgentKey: agentKey });
          setStatus('ready');
        })
        .catch(() => {
          if (controller.signal.aborted) return;
          setResult({ rows: [], forQuery: q, forRole: role, forAgentKey: agentKey });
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

  const people = enabled && result.forQuery === query.trim() && result.forRole === role && result.forAgentKey === agentKey ? result.rows : EMPTY_PEOPLE;
  return { people, status, retry: () => setAttempt((n) => n + 1) };
}

/** You first, then the others in the order the server sent them; people with nothing you can read here go last. */
export function rankPeople(people: PersonOption[]) {
  const peopleRows = [...people].sort((a, b) => Number(Boolean(b.isCurrentUser)) - Number(Boolean(a.isCurrentUser)));
  const linkedRows = peopleRows.filter((p) => p.linked !== false);
  const memberRows = peopleRows.filter((p) => p.linked === false);
  return { peopleRows, linkedRows, memberRows, hits: [...linkedRows, ...memberRows].slice(0, HIT_LIMIT) };
}

/** One status for two lookups: a failure of either shows, and the list is ready when both answered. */
export function combineStatus(a: PeopleStatus, b: PeopleStatus): PeopleStatus {
  if (a === 'error' || b === 'error') return 'error';
  if (a === 'ready' && b === 'ready') return 'ready';
  if (a === 'short' || b === 'short') return 'short';
  if (a === 'idle' && b === 'idle') return 'idle';
  return 'loading';
}
