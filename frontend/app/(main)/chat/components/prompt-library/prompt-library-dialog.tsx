'use client';

import React, { useCallback, useEffect, useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text, TextArea, TextField } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Card } from '@/app/components/ui/card';
import { SearchField } from '@/app/components/ui/search-field';
import { SegmentedTabs } from '@/app/components/ui/segmented-tabs';
import { IconButton } from '@/app/components/ui/icon-button';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { EmptyState } from '@/app/components/ui/empty-state';
import { selectIsAdmin, useUserStore } from '@/lib/store/user-store';
import {
  PROMPT_CONTENT_MAX_LENGTH,
  PROMPT_SEARCH_MAX_LENGTH,
  PROMPT_TITLE_MAX_LENGTH,
  PromptLibraryApi,
  type LibraryPrompt,
  type PromptScope,
} from './api';
import { ShimmerBar, SrLabel } from '@/app/components/data-display/page-skeletons';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';

const SEARCH_DEBOUNCE_MS = 250;

type Action = 'delete' | 'publish' | 'unpublish';

interface Editing {
  /** null: a new prompt. */
  id: string | null;
  title: string;
  content: string;
}

export interface PromptLibraryDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The text in the composer, offered as the text of a new prompt. */
  draft: string;
  onInsert: (content: string) => void;
}

/**
 * The composer's paste and drag handlers sit on an ancestor in the React tree, and React events travel through portals:
 * without this a paste into the editor would be turned into an attachment of the chat.
 */
const stop = (e: React.SyntheticEvent): void => e.stopPropagation();

export function PromptLibraryDialog({ open, onOpenChange, draft, onInsert }: PromptLibraryDialogProps) {
  const { t } = useTranslation();
  const isAdmin = useUserStore(selectIsAdmin) === true;
  const formId = useId();
  const userId = useUserStore((s) => s.profile?.userId ?? '');

  const [scope, setScope] = useState<PromptScope>('mine');
  const [search, setSearch] = useState('');
  const [query, setQuery] = useState('');
  const [prompts, setPrompts] = useState<LibraryPrompt[]>([]);
  const [page, setPage] = useState(1);
  const [totalPages, setTotalPages] = useState(0);
  const [isLoading, setIsLoading] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [reload, setReload] = useState(0);
  const [editing, setEditing] = useState<Editing | null>(null);
  const [confirming, setConfirming] = useState<{ id: string; action: Action } | null>(null);
  const [isBusy, setIsBusy] = useState(false);
  const insertedRef = useRef(false);
  /** Which list is shown, so that a "load more" answering after it was replaced is dropped. */
  const listRef = useRef(0);

  useEffect(() => {
    const timer = setTimeout(() => setQuery(search.trim()), SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [search]);

  useEffect(() => {
    if (open) return;
    setEditing(null);
    setConfirming(null);
    setSearch('');
    setQuery('');
    setScope('mine');
  }, [open]);

  // A new list: aborting the previous request keeps a slow answer from replacing a newer one.
  useEffect(() => {
    if (!open) return;
    listRef.current += 1;
    const controller = new AbortController();
    setIsLoading(true);
    setLoadFailed(false);
    setPrompts([]);
    setPage(1);
    setTotalPages(0);
    PromptLibraryApi.list(scope, query, 1, controller.signal).then(
      (result) => {
        if (controller.signal.aborted) return;
        setPrompts(result.prompts);
        setTotalPages(result.pagination.totalPages);
        setIsLoading(false);
      },
      () => {
        if (controller.signal.aborted) return;
        setLoadFailed(true);
        setIsLoading(false);
      },
    );
    return () => controller.abort();
  }, [open, scope, query, reload]);

  const loadMore = useCallback(async () => {
    const list = listRef.current;
    setIsLoading(true);
    try {
      const result = await PromptLibraryApi.list(scope, query, page + 1);
      if (list !== listRef.current) return;
      // A prompt changed since the first page moves up and would otherwise come twice.
      setPrompts((prev) => [...prev, ...result.prompts.filter((p) => !prev.some((q) => q._id === p._id))]);
      setPage(page + 1);
      setTotalPages(result.pagination.totalPages);
    } catch {
      // apiClient has shown the error
    } finally {
      if (list === listRef.current) setIsLoading(false);
    }
  }, [scope, query, page]);

  /** Runs a change, then lists again; a refusal may mean the list is out of date, so it is listed again too. */
  const change = async (run: () => Promise<unknown>, after?: () => void): Promise<void> => {
    if (isBusy) return;
    setIsBusy(true);
    try {
      await run();
      after?.();
    } catch {
      // apiClient has shown the error; the editor keeps what was typed
    } finally {
      setIsBusy(false);
      setConfirming(null);
      setReload((n) => n + 1);
    }
  };

  const canSave =
    editing !== null &&
    editing.title.trim() !== '' &&
    editing.content.trim() !== '' &&
    editing.content.length <= PROMPT_CONTENT_MAX_LENGTH;

  const save = () => {
    if (!editing || !canSave) return;
    const input = { title: editing.title.trim(), content: editing.content };
    const { id } = editing;
    void change(
      () => (id ? PromptLibraryApi.update(id, input) : PromptLibraryApi.create(input)),
      () => {
        setEditing(null);
        if (!id) setScope('mine');
      },
    );
  };

  const act = (id: string, action: Action) => {
    const call = { delete: PromptLibraryApi.remove, publish: PromptLibraryApi.publish, unpublish: PromptLibraryApi.unpublish }[action];
    void change(() => call(id));
  };

  const confirmText = (prompt: LibraryPrompt, action: Action): string => {
    if (action === 'delete') return t('chat.promptLibrary.confirmDelete');
    if (action === 'publish') return t('chat.promptLibrary.confirmPublish');
    return prompt.createdBy === userId
      ? t('chat.promptLibrary.confirmUnpublish')
      : t('chat.promptLibrary.confirmUnpublishOthers');
  };

  const iconAction = (label: string, icon: string, onClick: () => void) => (
    <IconButton icon={icon} type="button" className="touch-size" aria-label={label} tooltip disabled={isBusy} onClick={onClick} />
  );

  const row = (prompt: LibraryPrompt) => {
    const isOwn = prompt.createdBy === userId;
    const isPublished = prompt.visibility === 'org';
    const canChange = isPublished ? isAdmin : isOwn;
    return (
      <Card key={prompt._id} data-testid="prompt-row" padding="sm" interactive>
        <Flex align="center" gap="2">
          <button
            type="button"
            onClick={() => {
              insertedRef.current = true;
              onInsert(prompt.content);
              onOpenChange(false);
            }}
            aria-label={t('chat.promptLibrary.insert', { title: prompt.title })}
            style={{ flex: 1, minWidth: 0, textAlign: 'left', background: 'none', border: 'none', padding: 0, cursor: 'pointer', color: 'inherit', font: 'inherit' }}
          >
            <Flex align="center" gap="2" style={{ minWidth: 0 }}>
              <Text size="2" weight="medium" truncate>{prompt.title}</Text>
              {scope === 'mine' && isPublished && <Badge tone="accent">{t('chat.promptLibrary.published')}</Badge>}
            </Flex>
            {/* Plain text only: published prompts are other people's input. */}
            <Text
              as="p"
              size="1"
              color="gray"
              style={{ whiteSpace: 'pre-wrap', wordBreak: 'break-word', display: '-webkit-box', WebkitLineClamp: 2, WebkitBoxOrient: 'vertical', overflow: 'hidden' }}
            >
              {prompt.content}
            </Text>
          </button>
          <Flex gap="1" style={{ flexShrink: 0 }}>
            {isAdmin && isOwn && !isPublished &&
              iconAction(t('chat.promptLibrary.publish'), 'publish', () => setConfirming({ id: prompt._id, action: 'publish' }))}
            {isAdmin && isPublished &&
              iconAction(t('chat.promptLibrary.unpublish'), 'public_off', () => setConfirming({ id: prompt._id, action: 'unpublish' }))}
            {canChange &&
              iconAction(t('chat.promptLibrary.edit'), 'edit', () =>
                setEditing({ id: prompt._id, title: prompt.title, content: prompt.content }))}
            {canChange &&
              iconAction(t('chat.promptLibrary.delete'), 'delete', () => setConfirming({ id: prompt._id, action: 'delete' }))}
          </Flex>
        </Flex>
        {confirming?.id === prompt._id && (
          <Flex align="center" justify="between" gap="2" wrap="wrap" mt="2" role="alert">
            <Text size="1" style={{ flex: '1 1 200px' }}>{confirmText(prompt, confirming.action)}</Text>
            <Flex gap="2">
              <Button intent="secondary" size="sm" type="button" disabled={isBusy} onClick={() => setConfirming(null)}>
                {t('chat.promptLibrary.cancel')}
              </Button>
              <Button
                intent={confirming.action === 'delete' ? 'danger' : 'primary'}
                size="sm"
                type="button"
                loading={isBusy}
                onClick={() => act(prompt._id, confirming.action)}
              >
                {t(`chat.promptLibrary.${confirming.action}`)}
              </Button>
            </Flex>
          </Flex>
        )}
      </Card>
    );
  };

  return (
    <AppDialog
      open={open}
      onOpenChange={onOpenChange}
      width="lg"
      title={
        editing
          ? t(editing.id ? 'chat.promptLibrary.editTitle' : 'chat.promptLibrary.newTitle')
          : t('chat.promptLibrary.title')
      }
      onPaste={stop}
      onDrop={stop}
      onDragOver={stop}
      onDragEnter={stop}
      onDragLeave={stop}
      onFocus={stop}
      onClick={stop}
      // after an insert the composer takes the focus, not the button that opened the dialog
      onCloseAutoFocus={(e) => {
        if (insertedRef.current) e.preventDefault();
        insertedRef.current = false;
      }}
      footer={
        editing && (
          <>
            <Button intent="secondary" type="button" disabled={isBusy} onClick={() => setEditing(null)}>
              {t('chat.promptLibrary.cancel')}
            </Button>
            <Button type="submit" form={formId} loading={isBusy} disabled={!canSave}>
              {t('chat.promptLibrary.save')}
            </Button>
          </>
        )
      }
    >
      {editing ? (
        <form
          id={formId}
          className="enter-fade"
          onSubmit={(e) => {
            e.preventDefault();
            save();
          }}
        >
          <Flex direction="column" gap="3">
            <label>
              <Text as="div" size="2" weight="medium" mb="1">{t('chat.promptLibrary.nameLabel')}</Text>
              <TextField.Root
                autoFocus
                value={editing.title}
                disabled={isBusy}
                maxLength={PROMPT_TITLE_MAX_LENGTH}
                onChange={(e) => setEditing({ ...editing, title: e.target.value })}
              />
            </label>
            <label>
              <Text as="div" size="2" weight="medium" mb="1">{t('chat.promptLibrary.textLabel')}</Text>
              <TextArea
                rows={8}
                value={editing.content}
                disabled={isBusy}
                onChange={(e) => setEditing({ ...editing, content: e.target.value })}
              />
            </label>
            {/* No maxLength on the text: it would silently cut a long paste. */}
            <Text size="1" color={editing.content.length > PROMPT_CONTENT_MAX_LENGTH ? 'red' : 'gray'}>
              {editing.content.length} / {PROMPT_CONTENT_MAX_LENGTH}
            </Text>
          </Flex>
        </form>
      ) : (
        <Flex direction="column" gap="3">
          <Flex align="center" justify="between" gap="2" wrap="wrap">
            <SegmentedTabs<PromptScope>
              value={scope}
              onValueChange={(value) => {
                setScope(value);
                setConfirming(null);
              }}
              items={[
                { value: 'mine', label: t('chat.promptLibrary.mine') },
                { value: 'org', label: t('chat.promptLibrary.org') },
              ]}
            />
            <Button icon="add" type="button" onClick={() => setEditing({ id: null, title: '', content: draft })}>
              {t(draft.trim() ? 'chat.promptLibrary.saveDraft' : 'chat.promptLibrary.new')}
            </Button>
          </Flex>
          <SearchField
            value={search}
            maxLength={PROMPT_SEARCH_MAX_LENGTH}
            placeholder={t('chat.promptLibrary.search')}
            onChange={setSearch}
          />
          <Flex direction="column" gap="2">
            {prompts.map(row)}
            {isLoading && prompts.length === 0 && (
              <Flex role="status" aria-busy="true" direction="column" gap="2" style={{ position: 'relative' }}>
                <SrLabel />
                {/* Shaped like a prompt row: title over a two-line preview. */}
                {[0, 1, 2].map((i) => (
                  <Flex
                    key={i}
                    direction="column"
                    gap="2"
                    className="card"
                    data-padding="sm"
                  >
                    <ShimmerBar width="40%" height={14} delay={i * 100} />
                    <ShimmerBar width="90%" height={11} delay={i * 100 + 40} />
                    <ShimmerBar width="60%" height={11} delay={i * 100 + 80} />
                  </Flex>
                ))}
              </Flex>
            )}
            {isLoading && prompts.length > 0 && (
              <ListSkeleton variant="two-line" count={2} style={{ padding: 'var(--space-3) 0' }} />
            )}
            {!isLoading && loadFailed && (
              <Flex direction="column" align="center" gap="2" p="3">
                <Text size="2" color="gray">{t('chat.promptLibrary.loadFailed')}</Text>
                <Button intent="secondary" size="sm" type="button" onClick={() => setReload((n) => n + 1)}>
                  {t('chat.promptLibrary.retry')}
                </Button>
              </Flex>
            )}
            {!isLoading && !loadFailed && prompts.length === 0 && (
              <EmptyState
                icon={<MaterialIcon name={query ? 'search' : 'bookmarks'} size={24} color="var(--text-secondary)" />}
                title={
                  query
                    ? t('chat.promptLibrary.noMatches')
                    : t(scope === 'mine' ? 'chat.promptLibrary.emptyMine' : 'chat.promptLibrary.emptyOrg')
                }
              />
            )}
            {!isLoading && page < totalPages && (
              <Button intent="secondary" type="button" onClick={() => void loadMore()}>
                {t('chat.promptLibrary.loadMore')}
              </Button>
            )}
          </Flex>
        </Flex>
      )}
    </AppDialog>
  );
}
