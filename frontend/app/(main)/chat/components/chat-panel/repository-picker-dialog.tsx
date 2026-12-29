'use client';

import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Box, Flex, Select, Text } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { Notice } from '@/app/components/ui/notice';
import { SearchField } from '@/app/components/ui/search-field';
import { useTranslation } from 'react-i18next';
import { useRouter } from 'next/navigation';
import { useLingeringValue } from '@/lib/hooks/use-lingering-value';
import { formatRelativeTime } from '@/lib/utils/formatters';
import {
  RepositoryApi,
  type GithubBranch,
  type GithubConnection,
  type GithubRepository,
} from '@/chat/repository-api';
import { useRepositoryStore } from '@/chat/repository-store';
import { repositoryRefusalText } from '@/chat/harness-errors';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';

/** Where a person connects GitHub: their own actions, opened on the GitHub toolset. */
export const CONNECT_GITHUB_HREF = '/workspace/actions/personal?toolsetType=github';

const SEARCH_DELAY_MS = 250;
const ROW_HEIGHT = 40;

type Load<T> = { state: 'loading' } | { state: 'failed' } | { state: 'ready'; value: T };

export interface RepositoryPickerDialogProps {
  /** The saved chat it saves to; null for a new chat, whose first message carries the choice. */
  session: { agentId?: string; sessionId: string } | null;
  /** The agent whose new chat it is (null: the assistant). */
  agentId: string | null;
}

/**
 * "Work on a repository" (WP-26 GIT-FLOW): a GitHub connection, one of its repositories and the branch to start
 * from. A new chat holds the choice for its first message; a saved chat saves it at once, and a refusal reads as a
 * plain line in the dialog.
 */
export function RepositoryPickerDialog({ session, agentId }: RepositoryPickerDialogProps) {
  const open = useRepositoryStore((s) => s.pickerOpen);
  const close = useRepositoryStore((s) => s.closePicker);
  // Its state is one visit's: gone once it has closed, not when it starts to.
  const shown = useLingeringValue(open || null);
  return shown.value ? <Picker session={session} agentId={agentId} open={shown.open} onClose={close} /> : null;
}

function Picker({ session, agentId, open, onClose }: RepositoryPickerDialogProps & { open: boolean; onClose: () => void }) {
  const { t } = useTranslation();
  const router = useRouter();
  const [connections, setConnections] = useState<Load<GithubConnection[]>>({ state: 'loading' });
  const [instanceId, setInstanceId] = useState<string | null>(null);
  const [search, setSearch] = useState('');
  const [query, setQuery] = useState('');
  const [repos, setRepos] = useState<Load<{ items: GithubRepository[]; page: number; hasMore: boolean }>>({ state: 'loading' });
  const [selected, setSelected] = useState<GithubRepository | null>(null);
  const [branches, setBranches] = useState<GithubBranch[]>([]);
  const [branch, setBranch] = useState<string>('');
  const [saving, setSaving] = useState(false);
  const [refusal, setRefusal] = useState<string | null>(null);
  const searchSeq = useRef(0);

  useEffect(() => {
    let live = true;
    RepositoryApi.connections()
      .then((value) => {
        if (!live) return;
        setConnections({ state: 'ready', value });
        setInstanceId(value[0]?.instanceId ?? null);
      })
      .catch(() => live && setConnections({ state: 'failed' }));
    return () => {
      live = false;
    };
  }, []);

  useEffect(() => {
    const timer = setTimeout(() => setQuery(search), SEARCH_DELAY_MS);
    return () => clearTimeout(timer);
  }, [search]);

  useEffect(() => {
    if (!instanceId) return;
    const seq = ++searchSeq.current;
    setRepos({ state: 'loading' });
    RepositoryApi.repositories(instanceId, query, 1)
      .then((page) => {
        if (seq === searchSeq.current) setRepos({ state: 'ready', value: { items: page.repositories, page: page.page, hasMore: page.hasMore } });
      })
      .catch(() => seq === searchSeq.current && setRepos({ state: 'failed' }));
  }, [instanceId, query]);

  useEffect(() => {
    setBranches([]);
    setBranch(selected?.defaultBranch ?? '');
    if (!selected || !instanceId) return;
    let live = true;
    RepositoryApi.branches(instanceId, selected.fullName)
      .then((list) => {
        if (!live) return;
        setBranches(list);
        const preferred = list.find((b) => b.default)?.name ?? selected.defaultBranch;
        setBranch(preferred || list[0]?.name || '');
      })
      .catch(() => undefined);
    return () => {
      live = false;
    };
  }, [selected, instanceId]);

  const loadMore = async () => {
    if (repos.state !== 'ready' || !instanceId) return;
    const seq = searchSeq.current;
    try {
      const next = await RepositoryApi.repositories(instanceId, query, repos.value.page + 1);
      if (seq !== searchSeq.current) return;
      setRepos({
        state: 'ready',
        value: { items: [...repos.value.items, ...next.repositories], page: next.page, hasMore: next.hasMore },
      });
    } catch {
      // The list keeps what it has; "Load more" stays to try again.
    }
  };

  const branchOptions = useMemo<GithubBranch[]>(() => {
    if (branches.length > 0) return branches;
    return selected?.defaultBranch ? [{ name: selected.defaultBranch, default: true }] : [];
  }, [branches, selected]);

  const use = async () => {
    if (!selected || !instanceId || saving) return;
    const choice = { url: selected.url, ...(branch ? { baseRef: branch } : {}), toolsetInstanceId: instanceId };
    if (!session) {
      useRepositoryStore.getState().setPending({ ...choice, agentId, fullName: selected.fullName });
      onClose();
      return;
    }
    setSaving(true);
    setRefusal(null);
    const answer = await RepositoryApi.put(session, choice);
    setSaving(false);
    if ('refused' in answer) {
      setRefusal(repositoryRefusalText(answer.refused));
      return;
    }
    useRepositoryStore.getState().setView(session.sessionId, answer.view);
    onClose();
  };

  const dialog = {
    open,
    onOpenChange: (next: boolean) => {
      if (!next) onClose();
    },
    title: t('chat.repository.picker.title'),
    'data-testid': 'repo-picker',
  };
  const cancel = (
    <Button intent="secondary" onClick={onClose}>
      {t('chat.repository.picker.cancel')}
    </Button>
  );

  if (connections.state === 'loading') {
    return (
      <AppDialog {...dialog} footer={cancel}>
        <div data-testid="repo-picker-loading">
          <ListSkeleton variant="menu-row" rowHeight={ROW_HEIGHT} count={5} statusLabel={t('chat.repository.picker.loading')} />
        </div>
      </AppDialog>
    );
  }

  if (connections.state === 'failed' || connections.value.length === 0) {
    const failed = connections.state === 'failed';
    return (
      <AppDialog
        {...dialog}
        footer={
          <>
            {cancel}
            {failed ? null : (
              <Button
                data-testid="repo-picker-connect-github"
                onClick={() => {
                  onClose();
                  router.push(CONNECT_GITHUB_HREF);
                }}
              >
                {t('chat.repository.picker.connectGithub')}
              </Button>
            )}
          </>
        }
      >
        <Notice tone={failed ? 'danger' : 'warning'} data-testid={failed ? 'repo-picker-connections-failed' : 'repo-picker-connect'}>
          {failed ? t('chat.repository.picker.connectionsFailed') : t('chat.repository.picker.connectFirst')}
        </Notice>
      </AppDialog>
    );
  }

  const list = connections.value;
  return (
    <AppDialog
      {...dialog}
      footer={
        <>
          {cancel}
          <Button data-testid="repo-picker-use" disabled={!selected || saving} loading={saving} onClick={() => void use()}>
            {t('chat.repository.picker.use')}
          </Button>
        </>
      }
    >
      <Flex direction="column" gap="4" className="enter-fade">
        <Flex direction="column" gap="1">
          <Text size="2" weight="medium" as="label">
            {t('chat.repository.picker.connection')}
          </Text>
          <Select.Root value={instanceId ?? undefined} onValueChange={(value) => { setSelected(null); setInstanceId(value); }}>
            <Select.Trigger data-testid="repo-picker-connection" aria-label={t('chat.repository.picker.connection')} />
            <Select.Content position="popper">
              {list.map((c) => (
                <Select.Item key={c.instanceId} value={c.instanceId}>
                  {c.name}
                </Select.Item>
              ))}
            </Select.Content>
          </Select.Root>
        </Flex>

        <Flex direction="column" gap="1">
          <Text size="2" weight="medium" as="label" htmlFor="repo-picker-search">
            {t('chat.repository.picker.repository')}
          </Text>
          <SearchField
            id="repo-picker-search"
            data-testid="repo-picker-search"
            value={search}
            placeholder={t('chat.repository.picker.search')}
            onChange={setSearch}
          />
          <Box
            role="listbox"
            aria-label={t('chat.repository.picker.repository')}
            data-testid="repo-picker-list"
            style={{
              border: '1px solid var(--border-default)',
              borderRadius: 'var(--radius-3)',
              overflowY: 'auto',
              maxHeight: 220,
              minHeight: ROW_HEIGHT * 2,
            }}
          >
            {repos.state === 'loading' ? (
              <ListSkeleton variant="menu-row" count={6} statusLabel={t('chat.repository.picker.loading')} />
            ) : repos.state === 'failed' ? (
              <Text as="p" size="2" color="gray" style={{ padding: 'var(--space-3)', margin: 0 }}>
                {t('chat.repository.picker.reposFailed')}
              </Text>
            ) : repos.value.items.length === 0 ? (
              <Text as="p" size="2" color="gray" data-testid="repo-picker-empty" style={{ padding: 'var(--space-3)', margin: 0 }}>
                {query.trim() ? t('chat.repository.picker.noMatch') : t('chat.repository.picker.none')}
              </Text>
            ) : (
              <>
                {repos.value.items.map((repo, index) => (
                  <RepositoryRow
                    key={repo.fullName}
                    repo={repo}
                    first={index === 0}
                    selected={selected?.fullName === repo.fullName}
                    onSelect={() => setSelected(repo)}
                  />
                ))}
                {repos.value.hasMore ? (
                  <Flex justify="center" p="1" style={{ borderTop: '1px solid var(--border-subtle)' }}>
                    <Button intent="link" size="sm" onClick={() => void loadMore()}>
                      {t('chat.repository.picker.loadMore')}
                    </Button>
                  </Flex>
                ) : null}
              </>
            )}
          </Box>
        </Flex>

        <Flex direction="column" gap="1">
          <Text size="2" weight="medium" as="label">
            {t('chat.repository.picker.branch')}
          </Text>
          <Select.Root value={branch || undefined} onValueChange={setBranch} disabled={!selected}>
            <Select.Trigger
              data-testid="repo-picker-branch"
              aria-label={t('chat.repository.picker.branch')}
              placeholder={t('chat.repository.picker.branchFirst')}
            />
            <Select.Content position="popper">
              {branchOptions.map((b) => (
                <Select.Item key={b.name} value={b.name}>
                  {b.default ? t('chat.repository.picker.defaultBranch', { branch: b.name }) : b.name}
                </Select.Item>
              ))}
            </Select.Content>
          </Select.Root>
        </Flex>

        {selected ? (
          <Card data-testid="repo-picker-note" surface="subtle" padding="sm">
            <Text as="p" size="2" color="gray" style={{ margin: 0 }}>
              {t('chat.repository.picker.whatHappens')}
            </Text>
            <Box asChild style={{ margin: 'var(--space-1) 0 0', paddingLeft: 18, color: 'var(--text-secondary)', fontSize: 'var(--font-size-2)' }}>
              <ul>
                <li>{t('chat.repository.picker.noteCopy', { repository: selected.fullName })}</li>
                <li>{t('chat.repository.picker.noteBranch')}</li>
                <li>{t('chat.repository.picker.noteToken', { branch: branch || selected.defaultBranch })}</li>
                <li>{t('chat.repository.picker.notePullRequest', { branch: branch || selected.defaultBranch })}</li>
              </ul>
            </Box>
          </Card>
        ) : null}

        {refusal ? (
          <Notice tone="danger" role="alert" data-testid="repo-picker-refusal">
            {refusal}
          </Notice>
        ) : null}
      </Flex>
    </AppDialog>
  );
}

function RepositoryRow({
  repo,
  first,
  selected,
  onSelect,
}: {
  repo: GithubRepository;
  first: boolean;
  selected: boolean;
  onSelect: () => void;
}) {
  const { t } = useTranslation();
  const updated = Date.parse(repo.updatedAt);
  return (
    <Flex
      role="option"
      aria-selected={selected}
      tabIndex={0}
      data-testid="repo-picker-row"
      data-repository={repo.fullName}
      align="center"
      justify="between"
      gap="2"
      onClick={onSelect}
      className="hover-fill focus-ring-inset"
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          onSelect();
        }
      }}
      style={{
        minHeight: ROW_HEIGHT,
        padding: '0 var(--space-3)',
        borderTop: first ? undefined : '1px solid var(--border-subtle)',
        backgroundColor: selected ? 'var(--accent-a3)' : undefined,
        cursor: 'pointer',
      }}
    >
      <Flex align="center" gap="2" style={{ minWidth: 0 }}>
        <Text size="2" weight={selected ? 'medium' : undefined} style={{ overflowWrap: 'anywhere', minWidth: 0 }}>
          {repo.fullName}
        </Text>
        {repo.private ? (
          <Badge data-testid="repo-picker-private" style={{ flexShrink: 0 }}>
            {t('chat.repository.picker.private')}
          </Badge>
        ) : null}
      </Flex>
      {Number.isFinite(updated) ? (
        <Text size="1" color="gray" style={{ flexShrink: 0 }}>
          {t('chat.repository.picker.updated', { when: formatRelativeTime(updated) })}
        </Text>
      ) : null}
    </Flex>
  );
}
