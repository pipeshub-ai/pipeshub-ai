'use client';

import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Badge, Box, Button, Dialog, Flex, IconButton, SegmentedControl, Text, TextArea, TextField, Tooltip } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { EmptyState } from '@/app/components/ui/empty-state';
import { LoadingButton } from '@/app/components/ui/loading-button';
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
    <Tooltip content={label}>
      <IconButton
        type="button"
        variant="ghost"
        color="gray"
        size="2"
        className="touch-size"
        aria-label={label}
        disabled={isBusy}
        onClick={onClick}
      >
        <MaterialIcon name={icon} size={16} />
      </IconButton>
    </Tooltip>
  );

  const row = (prompt: LibraryPrompt) => {
    const isOwn = prompt.createdBy === userId;
    const isPublished = prompt.visibility === 'org';
    const canChange = isPublished ? isAdmin : isOwn;
    return (
      <Box
        key={prompt._id}
        data-testid="prompt-row"
        style={{ border: '1px solid var(--olive-5)', borderRadius: 'var(--radius-3)', padding: 'var(--space-2)' }}
      >
        <Flex align="start" gap="2">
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
              {scope === 'mine' && isPublished && <Badge size="1">{t('chat.promptLibrary.published')}</Badge>}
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
          <Flex gap="3" style={{ flexShrink: 0, paddingRight: 'var(--space-1)' }}>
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
              <Button type="button" size="1" variant="outline" color="gray" disabled={isBusy} onClick={() => setConfirming(null)}>
                {t('chat.promptLibrary.cancel')}
              </Button>
              <LoadingButton
                type="button"
                size="1"
                color={confirming.action === 'delete' ? 'red' : undefined}
                loading={isBusy}
                onClick={() => act(prompt._id, confirming.action)}
              >
                {t(`chat.promptLibrary.${confirming.action}`)}
              </LoadingButton>
            </Flex>
          </Flex>
        )}
      </Box>
    );
  };

  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Content
        maxWidth="560px"
        aria-describedby={undefined}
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
      >
        <Dialog.Title>
          {editing
            ? t(editing.id ? 'chat.promptLibrary.editTitle' : 'chat.promptLibrary.newTitle')
            : t('chat.promptLibrary.title')}
        </Dialog.Title>

        {editing ? (
          <form
            onSubmit={(e) => {
              e.preventDefault();
              save();
            }}
          >
            <Flex direction="column" gap="3">
              <label>
                <Text as="div" size="2" mb="1">{t('chat.promptLibrary.nameLabel')}</Text>
                <TextField.Root
                  autoFocus
                  value={editing.title}
                  disabled={isBusy}
                  maxLength={PROMPT_TITLE_MAX_LENGTH}
                  onChange={(e) => setEditing({ ...editing, title: e.target.value })}
                />
              </label>
              <label>
                <Text as="div" size="2" mb="1">{t('chat.promptLibrary.textLabel')}</Text>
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
              <Flex justify="end" gap="2">
                <Button type="button" variant="outline" color="gray" disabled={isBusy} onClick={() => setEditing(null)}>
                  {t('chat.promptLibrary.cancel')}
                </Button>
                <LoadingButton type="submit" loading={isBusy} disabled={!canSave}>
                  {t('chat.promptLibrary.save')}
                </LoadingButton>
              </Flex>
            </Flex>
          </form>
        ) : (
          <Flex direction="column" gap="3">
            <Flex align="center" justify="between" gap="2" wrap="wrap">
              <SegmentedControl.Root
                value={scope}
                onValueChange={(value) => {
                  setScope(value as PromptScope);
                  setConfirming(null);
                }}
              >
                <SegmentedControl.Item value="mine">{t('chat.promptLibrary.mine')}</SegmentedControl.Item>
                <SegmentedControl.Item value="org">{t('chat.promptLibrary.org')}</SegmentedControl.Item>
              </SegmentedControl.Root>
              <Button type="button" size="2" onClick={() => setEditing({ id: null, title: '', content: draft })}>
                <MaterialIcon name="add" size={16} />
                {t(draft.trim() ? 'chat.promptLibrary.saveDraft' : 'chat.promptLibrary.new')}
              </Button>
            </Flex>
            <TextField.Root
              value={search}
              maxLength={PROMPT_SEARCH_MAX_LENGTH}
              placeholder={t('chat.promptLibrary.search')}
              aria-label={t('chat.promptLibrary.search')}
              onChange={(e) => setSearch(e.target.value)}
            >
              <TextField.Slot>
                <MaterialIcon name="search" size={16} color="var(--gray-11)" />
              </TextField.Slot>
            </TextField.Root>
            <Flex direction="column" gap="2" style={{ maxHeight: '50vh', overflowY: 'auto' }}>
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
                      style={{ border: '1px solid var(--olive-5)', borderRadius: 'var(--radius-3)', padding: 'var(--space-2)' }}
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
                  <Button type="button" size="1" variant="soft" color="gray" onClick={() => setReload((n) => n + 1)}>
                    {t('chat.promptLibrary.retry')}
                  </Button>
                </Flex>
              )}
              {!isLoading && !loadFailed && prompts.length === 0 && (
                <EmptyState
                  icon={<MaterialIcon name={query ? 'search' : 'bookmarks'} size={24} color="var(--gray-11)" />}
                  title={
                    query
                      ? t('chat.promptLibrary.noMatches')
                      : t(scope === 'mine' ? 'chat.promptLibrary.emptyMine' : 'chat.promptLibrary.emptyOrg')
                  }
                />
              )}
              {!isLoading && page < totalPages && (
                <Button type="button" variant="soft" color="gray" onClick={() => void loadMore()}>
                  {t('chat.promptLibrary.loadMore')}
                </Button>
              )}
            </Flex>
            <Flex justify="end">
              <Dialog.Close>
                <Button type="button" variant="soft" color="gray">{t('chat.promptLibrary.close')}</Button>
              </Dialog.Close>
            </Flex>
          </Flex>
        )}
      </Dialog.Content>
    </Dialog.Root>
  );
}
