'use client';

import { useEffect, useId, useRef, useState } from 'react';
import { Flex, Select, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Card } from '@/app/components/ui/card';
import { SearchField } from '@/app/components/ui/search-field';
import { useTranslation } from 'react-i18next';
import { GraphApi } from '../api';
import type { CodeRepoInfo, SearchMatch } from '../types';

export interface SearchPick {
  repo: string;
  filePath: string;
  qualifiedName: string;
}

export interface SearchBoxApi {
  repos: () => Promise<CodeRepoInfo[]>;
  search: (body: { repo: string; pattern: string; include_tests?: boolean }) => Promise<SearchMatch[] & { truncated?: boolean }>;
}

export interface SearchBoxProps {
  includeTests: boolean;
  /** A repository to start in (from a link). */
  initialRepo?: string | null;
  /** Set from outside, for example when a repository name in the start screen is clicked. */
  pinnedRepo?: string | null;
  onPick: (pick: SearchPick) => void;
  api?: SearchBoxApi;
  /** Milliseconds to wait after typing before asking. */
  debounceMs?: number;
  /** Focus the input when this changes (the `/` shortcut). */
  focusSignal?: number;
}

/** Hits asked for; a full list means there may be more, so the box says to narrow the search. */
export const SEARCH_PAGE = 20;

type State = 'idle' | 'loading' | 'done' | 'failed';

// Definitions people look for first: a type, then something that runs, then the rest (a field named the same).
const KIND_RANK: Record<string, number> = { class: 0, interface: 0, function: 1, method: 2 };

/**
 * The hits in the order a person wants them: the name typed exactly (case and all) first, then by kind, then as
 * the server gave them. The server matches the name without case and orders by file.
 */
export function rankHits(matches: SearchMatch[], pattern: string): SearchMatch[] {
  const nameOf = (m: SearchMatch) => m.qualified_name.replace(/^[a-z_]+:/, '').split('.').pop() ?? '';
  // The server's rule for what was asked: `function:target` and `Store.target` search for `target`.
  const wanted = pattern.split(':').pop()?.split('.').pop() ?? pattern;
  const score = (m: SearchMatch) => [nameOf(m) === wanted ? 0 : 1, KIND_RANK[m.kind ?? ''] ?? 3];
  return matches
    .map((m, i) => ({ m, i, s: score(m) }))
    .sort((a, b) => a.s[0] - b.s[0] || a.s[1] - b.s[1] || a.i - b.i)
    .map(({ m }) => m);
}

/**
 * Search first: a name in one repository, then a click opens its graph. The repository list is the
 * one the caller can read, so no name is offered that they could not. A failed search says so and
 * never reads as "no matches".
 */
export function SearchBox({ includeTests, initialRepo, pinnedRepo, onPick, api = GraphApi, debounceMs = 250, focusSignal }: SearchBoxProps) {
  const { t } = useTranslation();
  const listId = useId();
  const input = useRef<HTMLInputElement>(null);
  const repoTrigger = useRef<HTMLButtonElement>(null);
  const [repos, setRepos] = useState<CodeRepoInfo[] | null>(null);
  const [reposFailed, setReposFailed] = useState(false);
  const [repo, setRepo] = useState<string>(initialRepo ?? '');
  const [query, setQuery] = useState('');
  const [hits, setHits] = useState<SearchMatch[]>([]);
  // The server had more matches than it sent: say so even when fewer than a page are left after filtering.
  const [truncated, setTruncated] = useState(false);
  const [state, setState] = useState<State>('idle');
  const [active, setActive] = useState(-1);
  const [dismissed, setDismissed] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const pinned = useRef(pinnedRepo);
  pinned.current = pinnedRepo;

  useEffect(() => {
    let alive = true;
    api.repos().then(
      (list) => {
        if (!alive) return;
        setRepos(list);
        // The repository already open wins. A name the link gave that is not readable is ignored.
        setRepo((current) => {
          const want = pinned.current;
          if (want && list.some((r) => r.repo === want)) return want;
          return list.some((r) => r.repo === current) ? current : list.length === 1 ? list[0].repo : '';
        });
      },
      () => alive && setReposFailed(true),
    );
    return () => {
      alive = false;
    };
  }, [api]);

  useEffect(() => {
    if (pinnedRepo) setRepo(pinnedRepo);
  }, [pinnedRepo]);

  const focusSeen = useRef(focusSignal);
  useEffect(() => {
    // Only a press made while this box is on screen: an earlier one was meant for the box it replaced.
    if (focusSignal === focusSeen.current) return;
    focusSeen.current = focusSignal;
    // `/` goes to the search; with no repository chosen yet it goes to the repository choice instead.
    (input.current && !input.current.disabled ? input.current : repoTrigger.current)?.focus();
  }, [focusSignal]);

  // Each keystroke restarts the wait; an answer for an older query is dropped.
  useEffect(() => {
    const pattern = query.trim();
    if (!repo || pattern.length < 2) {
      setHits([]);
      setActive(-1);
      setState('idle');
      return;
    }
    let alive = true;
    setState('loading');
    const timer = setTimeout(() => {
      api.search({ repo, pattern, include_tests: includeTests }).then(
        (matches) => {
          if (!alive) return;
          setHits(rankHits(matches, pattern));
          setTruncated(Boolean(matches.truncated));
          setDismissed(false);
          setActive(0);
          setState('done');
        },
        () => {
          if (!alive) return;
          setHits([]);
          setState('failed');
        },
      );
    }, debounceMs);
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [api, repo, query, includeTests, debounceMs]);

  // A click anywhere else closes the list (the typed text stays).
  useEffect(() => {
    const onDown = (event: PointerEvent) => {
      if (root.current && !root.current.contains(event.target as Node)) setDismissed(true);
    };
    document.addEventListener('pointerdown', onDown);
    return () => document.removeEventListener('pointerdown', onDown);
  }, []);

  const pick = (hit: SearchMatch) => {
    onPick({ repo: hit.repo ?? repo, filePath: hit.file_path, qualifiedName: hit.qualified_name });
    setQuery('');
    setHits([]);
    setActive(-1);
    setState('idle');
  };

  const onKeyDown = (event: React.KeyboardEvent) => {
    if (event.key === 'ArrowDown' && hits.length) {
      event.preventDefault();
      setActive((i) => Math.min(hits.length - 1, i + 1));
    } else if (event.key === 'ArrowUp' && hits.length) {
      event.preventDefault();
      setActive((i) => Math.max(0, i - 1));
    } else if (event.key === 'Enter' && hits.length) {
      pick(hits[Math.max(0, active)]);
    } else if (event.key === 'Escape') {
      setQuery('');
      setActive(-1);
    }
  };

  return (
    <Flex ref={root} direction="column" gap="2" style={{ position: 'relative' }}>
      <Flex gap="2" wrap="wrap" align="center">
        <Select.Root value={repo} onValueChange={setRepo} disabled={!repos?.length}>
          <Select.Trigger ref={repoTrigger} aria-label={t('graph.ui.search.repo')} placeholder={t('graph.ui.search.repoPlaceholder')} />
          <Select.Content>
            {(repos ?? []).map((r) => (
              <Select.Item key={`${r.connector_id}:${r.repo}`} value={r.repo}>
                {r.repo}
              </Select.Item>
            ))}
          </Select.Content>
        </Select.Root>
        <SearchField
          ref={input}
          loading={state === 'loading'}
          style={{ flex: '1 1 220px', minWidth: 0 }}
          value={query}
          placeholder={repo ? t('graph.ui.search.placeholder') : t('graph.ui.search.chooseFirst')}
          aria-label={t('graph.ui.search.label')}
          role="combobox"
          aria-autocomplete="list"
          aria-haspopup="listbox"
          aria-expanded={hits.length > 0}
          aria-controls={listId}
          aria-activedescendant={active >= 0 ? `${listId}-${active}` : undefined}
          disabled={!repo}
          onChange={(value) => {
            setDismissed(false);
            setQuery(value);
          }}
          onFocus={() => setDismissed(false)}
          onKeyDown={onKeyDown}
        />
      </Flex>
      {reposFailed ? <Text size="1" color="red">{t('graph.error.unavailable')}</Text> : null}
      {repos && repos.length === 0 ? <Text size="1" color="gray">{t('graph.ui.search.noRepos')}</Text> : null}
      {/* Hints and results messages sit in the flow under the box (an empty region takes no room), so they never lie over the line below. */}
      <div role="status" aria-live="polite" style={{ display: 'contents' }}>
        {state === 'idle' && repo && query.trim().length === 1 ? <Text size="1" color="gray">{t('graph.ui.search.minChars')}</Text> : null}
        {state === 'failed' ? <Text size="1" color="red">{t('graph.error.unavailable')}</Text> : null}
        {/* No match shown is not "no match" when the server held some back. */}
        {state === 'done' && hits.length === 0 ? <Text size="1" color="gray">{t(truncated ? 'graph.ui.search.noneShown' : 'graph.ui.search.noMatches')}</Text> : null}
      </div>
      {/* A popover over the page, so typing never pushes the graph down. */}
      {hits.length > 0 && !dismissed ? (
      <Card
        padding="none"
        className="enter-fade"
        style={{ position: 'absolute', top: 'calc(100% + var(--space-1))', left: 0, right: 0, zIndex: 'var(--z-float)', boxShadow: 'var(--shadow-4)' }}
      >
      <ul
        id={listId}
        role="listbox"
        aria-label={t('graph.ui.search.results')}
        style={{ listStyle: 'none', margin: 0, padding: 4, maxHeight: 320, overflowY: 'auto' }}
      >
        {hits.map((hit, i) => (
          <li
            key={`${hit.file_path}#${hit.qualified_name}`}
            id={`${listId}-${i}`}
            role="option"
            aria-selected={i === active}
            onClick={() => pick(hit)}
            className="hover-fill"
            style={{ cursor: 'pointer', padding: '6px 8px', borderRadius: 'var(--radius-2)', background: i === active ? 'var(--accent-3)' : undefined }}
          >
            <Flex gap="2" align="center">
              {hit.kind ? <Badge>{hit.kind}</Badge> : null}
              <Text size="2" weight="medium" style={{ overflowWrap: 'anywhere' }}>{hit.qualified_name.replace(/^[a-z]+:/, '')}</Text>
              <Text size="1" color="gray" truncate>{hit.file_path}</Text>
            </Flex>
          </li>
        ))}
      </ul>
      {/* Under the list, inside its popover, so the list can never cover it. */}
      {truncated || hits.length >= SEARCH_PAGE ? (
        <Text as="p" size="1" color="gray" role="status" style={{ margin: 0, padding: '4px 12px 8px' }}>{t('graph.ui.search.more')}</Text>
      ) : null}
      </Card>
      ) : null}
    </Flex>
  );
}
