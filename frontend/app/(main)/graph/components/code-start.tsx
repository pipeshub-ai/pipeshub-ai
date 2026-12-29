'use client';

import { useEffect, useState } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { useTranslation } from 'react-i18next';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Notice } from '@/app/components/ui/notice';
import { GraphApi } from '../api';
import type { CodeRepoInfo } from '../types';
import { SearchBox, type SearchPick } from './search-box';

const CODE_FILE = /\.(py|ts|tsx|js|jsx|go|rs|java|kt|rb|php|c|cc|cpp|h|cs)$/i;

/** One repository's list scrolls inside this height, so a repository with many starting points never pushes the next one away. */
const LIST_HEIGHT = 232;

export interface CodeOpen {
  repo: string;
  filePath: string;
  qualifiedName?: string;
}

interface StartNode {
  repo: string;
  filePath: string;
  qualifiedName?: string;
  label: string;
  detail: string;
}

/** A name the person can read: `method:Task.to_dict` becomes `Task.to_dict`. */
function plainName(qualified: string): string {
  return qualified.replace(/^[a-z]+:/, '');
}

/**
 * The code tab before anything is drawn. Search comes first; under it each repository offers places to start: a function
 * nothing else calls, or, when there is none, a file. The person opens one of those, so no name has to be known.
 */
export function CodeStart(props: { includeTests: boolean; initialRepo?: string | null; focusSignal?: number; onPick: (pick: CodeOpen) => void }) {
  const { t } = useTranslation();
  const [repos, setRepos] = useState<CodeRepoInfo[] | null>(null);
  const [starts, setStarts] = useState<Record<string, StartNode[]>>({});
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let alive = true;
    setFailed(false);
    GraphApi.repos().then(
      async (list) => {
        if (!alive) return;
        setRepos(list);
        await Promise.all(list.map(async (repo) => {
          const nodes = await startsFor(repo.repo);
          // Each list appears as it arrives, so one slow repository does not hold back the others.
          if (alive) setStarts((current) => ({ ...current, [repo.repo]: nodes }));
        }));
      },
      () => alive && setFailed(true),
    );
    return () => { alive = false; };
  }, [attempt]);

  return (
    <Flex direction="column" gap="4" style={{ maxWidth: 640, width: '100%', margin: '0 auto' }}>
      <Flex direction="column" gap="2">
        <Text size="3" weight="medium">{t('graph.code.searchTitle', { defaultValue: 'Find code' })}</Text>
        <SearchBox
          key={attempt}
          includeTests={props.includeTests}
          initialRepo={props.initialRepo}
          focusSignal={props.focusSignal}
          onPick={(pick: SearchPick) => props.onPick(pick)}
        />
      </Flex>
      {/* The search box above says that the repositories could not be read. */}
      {failed ? (
        <Button intent="secondary" size="sm" icon="refresh" onClick={() => setAttempt((n) => n + 1)} style={{ alignSelf: 'flex-start' }}>
          {t('graph.ui.action.retry')}
        </Button>
      ) : null}
      {!failed && repos === null ? <ListSkeleton variant="menu-row" count={3} /> : null}
      {repos && repos.length === 0 ? (
        <Notice tone="neutral">{t('graph.code.noRepos', { defaultValue: 'No repository is synced yet. Connect a code repository, wait for its sync, then return here.' })}</Notice>
      ) : null}
      {repos && repos.length > 0 ? (
        <Flex direction="column" gap="2">
          <Text size="3" weight="medium">{t('graph.code.startTitle', { defaultValue: 'Or start from a repository' })}</Text>
          <Text size="2" color="gray">{t('graph.code.lead', { defaultValue: 'You do not need to know a name. Open a starting point and the graph is drawn from there.' })}</Text>
        </Flex>
      ) : null}
      {(repos ?? []).map((repo) => {
        const nodes = starts[repo.repo];
        return (
          <Card key={`${repo.connector_id}:${repo.repo}`} padding="none" className="enter-fade">
            <Flex align="center" justify="between" gap="2" px="3" py="2" style={{ borderBottom: '1px solid var(--gray-a4)' }}>
              <Flex align="center" gap="2" style={{ minWidth: 0 }}>
                <MaterialIcon name="folder" size={18} color="var(--text-secondary)" />
                <Text size="2" weight="medium" truncate>{repo.repo}</Text>
              </Flex>
              {nodes ? <Badge className="figures">{nodes.length}</Badge> : null}
            </Flex>
            <div role="list" aria-label={repo.repo} style={{ maxHeight: LIST_HEIGHT, overflowY: 'auto', padding: 4 }}>
              {nodes === undefined ? <ListSkeleton variant="menu-row" count={3} statusLabel={t('graph.code.finding', { defaultValue: 'Finding where this repository starts…' })} /> : null}
              {nodes && nodes.length === 0 ? <Text as="p" size="1" color="gray" style={{ margin: 0, padding: '8px' }}>{t('graph.code.noStart', { defaultValue: 'Nothing in this repository can be opened yet.' })}</Text> : null}
              {nodes?.map((node) => (
                <div role="listitem" key={`${node.filePath}#${node.qualifiedName ?? ''}`}>
                  <Button
                    intent="quiet"
                    onClick={() => props.onPick(node)}
                    style={{ width: '100%', justifyContent: 'flex-start', height: 'auto', padding: '6px 8px', textAlign: 'start' }}
                  >
                    <Flex direction="column" align="start" gap="1" style={{ minWidth: 0, width: '100%' }}>
                      <Text size="2" weight="medium" style={{ overflowWrap: 'anywhere' }}>{node.label}</Text>
                      <Text size="1" color="gray" style={{ overflowWrap: 'anywhere' }}>{node.detail}</Text>
                    </Flex>
                  </Button>
                </div>
              ))}
            </div>
          </Card>
        );
      })}
    </Flex>
  );
}

async function startsFor(repo: string): Promise<StartNode[]> {
  try {
    const points = await GraphApi.entryPoints(repo);
    if (points.length > 0) {
      return points.slice(0, 20).map((point) => ({
        repo,
        filePath: point.file_path,
        qualifiedName: point.qualified_name,
        label: plainName(point.qualified_name),
        detail: `${point.file_path}${point.reason ? ` — ${point.reason}` : ''}`,
      }));
    }
  } catch {
    // A missing list falls through to the files in the repository.
  }
  try {
    let listing = await GraphApi.repoListing(repo, '/');
    if (listing.files.length === 0 && listing.directories.length > 0) {
      const folder = [...listing.directories].sort((a, b) => b.files - a.files)[0];
      listing = await GraphApi.repoListing(repo, folder.select);
    }
    const files = [...listing.files].sort((a, b) => Number(CODE_FILE.test(b.path)) - Number(CODE_FILE.test(a.path)));
    return files.slice(0, 20).map((file) => ({
      repo,
      filePath: file.path,
      label: file.path.split('/').pop() || file.path,
      detail: file.path,
    }));
  } catch {
    return [];
  }
}
