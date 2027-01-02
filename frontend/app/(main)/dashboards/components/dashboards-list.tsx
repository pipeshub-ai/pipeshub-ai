'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { Button, Flex, Table, Text, TextField, VisuallyHidden } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { PaginationFooter } from '@/app/components/data-display/pagination-footer';
import { ListRowsSkeleton } from '@/app/components/data-display/page-skeletons';
import { LibraryViews } from '@/app/components/library-views';
import { PinnedGroup } from '@/app/components/pins';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ItemActionMenu } from '@/knowledge-base/components/item-action-menu';
import { useDebouncedSearch } from '@/knowledge-base/hooks/use-debounced-search';
import { onSessionEnd } from '@/lib/api/session-cache';
import { formatRelativeTime } from '@/lib/utils/formatters';
import { DashboardsApi } from '../api';
import { formatNumber } from '../format';
import { sharedBy } from '../sharing-words';
import type { DashboardList } from '../types';
import { DeleteDialog, type ToDelete } from './delete-dialog';
import { Page, PageHeader } from './page-header';
import { PageMessage } from './page-message';

const PAGE_SIZE = 25;

export const dashboardHref = (id: string): string => `/dashboards/?dashboardId=${encodeURIComponent(id)}`;

/** A person's dashboards, as the second view of All artifacts. What is searched for stays out of the address. */
export function DashboardsList() {
  const { t } = useTranslation();
  const [input, setInput] = useState('');
  const search = useDebouncedSearch(input);
  const [page, setPage] = useState(1);
  const [answer, setAnswer] = useState<DashboardList | null>(null);
  const [failed, setFailed] = useState(false);
  const [loading, setLoading] = useState(true);
  const [toDelete, setToDelete] = useState<ToDelete | null>(null);
  const [turn, setTurn] = useState(0);
  const listRef = useRef<HTMLDivElement>(null);
  const reload = useCallback(() => setTurn((n) => n + 1), []);

  useEffect(() => {
    const aborter = new AbortController();
    setLoading(true);
    DashboardsApi.list({ search: search || undefined, page, limit: PAGE_SIZE }, aborter.signal).then(
      (list) => {
        if (aborter.signal.aborted) return;
        setAnswer(list);
        setFailed(false);
        setLoading(false);
      },
      () => {
        if (aborter.signal.aborted) return;
        setAnswer(null);
        setFailed(true);
        setLoading(false);
      },
    );
    const forget = onSessionEnd(({ refetch }) => {
      aborter.abort();
      setAnswer(null);
      setInput('');
      setToDelete(null);
      if (refetch) reload();
    });
    return () => {
      forget();
      aborter.abort();
    };
  }, [search, page, turn, reload]);

  const deleted = (id: string) => {
    setAnswer((now) => now && { ...now, items: now.items.filter((item) => item.id !== id) });
    // The row and its menu are gone; keep the keyboard's place in the list.
    listRef.current?.focus();
    if (page > 1 && answer?.items.length === 1) setPage(page - 1);
    else reload();
  };

  let body;
  if (failed) {
    body = (
      <PageMessage
        icon="cloud_off"
        title={t('dashboards.list.loadFailed')}
        description={t('dashboards.list.loadFailedHint')}
        action={<Button variant="soft" color="gray" onClick={reload}>{t('action.tryAgain')}</Button>}
      />
    );
  } else if (!answer) {
    body = <ListRowsSkeleton label={t('dashboards.title')} />;
  } else if (answer.items.length === 0) {
    body = search
      ? <PageMessage icon="search_off" title={t('dashboards.list.noMatches')} description={t('dashboards.list.noMatchesHint')} />
      : <PageMessage icon="monitoring" title={t('dashboards.list.empty')} description={t('dashboards.list.emptyHint')} />;
  } else {
    body = (
      <>
        <div style={{ flex: 1, minHeight: 0, overflowY: 'auto', padding: '0 var(--space-4)' }}>
          <Table.Root size="2" layout="fixed">
            <Table.Header>
              <Table.Row>
                <Table.ColumnHeaderCell>{t('dashboards.list.name')}</Table.ColumnHeaderCell>
                <Table.ColumnHeaderCell width="140px">{t('dashboards.list.saved')}</Table.ColumnHeaderCell>
                <Table.ColumnHeaderCell width="64px"><VisuallyHidden>{t('common.moreOptions')}</VisuallyHidden></Table.ColumnHeaderCell>
              </Table.Row>
            </Table.Header>
            <Table.Body>
              {answer.items.map((item) => (
                <Table.Row key={item.id} align="center">
                  <Table.RowHeaderCell>
                    <Link
                      href={dashboardHref(item.id)}
                      dir="auto"
                      className="touch-size"
                      style={{ display: 'flex', alignItems: 'center', color: 'var(--text-primary)', textDecoration: 'none', overflowWrap: 'anywhere' }}
                    >
                      {item.title}
                    </Link>
                    {item.relation === 'reader' || item.readers ? (
                      <Text as="p" size="1" style={{ margin: 0, color: 'var(--text-secondary)', overflowWrap: 'anywhere' }}>
                        {item.relation === 'reader' ? sharedBy(item.owner?.name, t) : t('dashboards.list.readers', { value: formatNumber(item.readers ?? 0) })}
                      </Text>
                    ) : null}
                  </Table.RowHeaderCell>
                  <Table.Cell><Text style={{ color: 'var(--text-secondary)' }}>{formatRelativeTime(Date.parse(item.savedAt))}</Text></Table.Cell>
                  <Table.Cell>
                    {item.relation === 'owner' ? (
                      <ItemActionMenu
                        triggerLabel={t('artifacts.moreActionsFor', { name: item.title })}
                        actions={[{ icon: 'delete', label: t('action.delete'), color: 'red', onClick: () => setToDelete({ id: item.id, title: item.title }) }]}
                      />
                    ) : null}
                  </Table.Cell>
                </Table.Row>
              ))}
            </Table.Body>
          </Table.Root>
        </div>
        {answer.pagination.totalPages > 1 ? <PaginationFooter pagination={answer.pagination} onPageChange={setPage} /> : null}
      </>
    );
  }

  return (
    <Page>
      <PageHeader title={t('nav.allArtifacts')} />
      <LibraryViews current="dashboards" />
      <PinnedGroup onEmptied={() => listRef.current?.focus()} />
      <Flex px="4" py="2" style={{ flexShrink: 0 }}>
        <TextField.Root
          value={input}
          onChange={(event) => {
            setInput(event.target.value);
            setPage(1);
          }}
          placeholder={t('dashboards.list.searchPlaceholder')}
          aria-label={t('dashboards.list.searchPlaceholder')}
          className="touch-size"
          style={{ width: '100%' }}
        >
          <TextField.Slot><MaterialIcon name="search" size={16} color="var(--text-secondary)" /></TextField.Slot>
        </TextField.Root>
      </Flex>
      <div
        ref={listRef}
        tabIndex={-1}
        role="group"
        aria-label={t('dashboards.title')}
        aria-busy={loading}
        style={{ flex: 1, minHeight: 0, display: 'flex', flexDirection: 'column', outline: 'none' }}
      >
        {body}
      </div>
      <DeleteDialog dashboard={toDelete} onClose={() => setToDelete(null)} onDeleted={deleted} />
    </Page>
  );
}
