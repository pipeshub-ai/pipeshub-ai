'use client';

import React from 'react';
import useSWR from 'swr';
import { useTranslation } from 'react-i18next';
import { Callout } from '@radix-ui/themes';
import { SWR_NS } from '@/lib/api/swr-cache';
import { CustomSourceApi } from './api';

export function useReopenState(sourceId: string) {
  return useSWR([SWR_NS.customSources, 'reopen-needed', sourceId], () => CustomSourceApi.reopenState(sourceId)).data;
}

/**
 * Shown only when the server says the source is closed until everything is sent again; unknown shows nothing.
 * It speaks about reading, the state badge about sending. No button: the person who runs the server reopens it.
 */
export function ReopenSection({ sourceId }: { sourceId: string }) {
  const { t } = useTranslation();
  const data = useReopenState(sourceId);
  if (!data?.needed) return null;

  const [title, description] = data.afterRestore ? ['title', 'description'] : ['closedTitle', 'closedDescription'];
  return (
    <Callout.Root color="amber" size="1">
      <Callout.Text weight="medium">{t(`workspace.customSources.reopen.${title}`)}</Callout.Text>
      <Callout.Text>{t(`workspace.customSources.reopen.${description}`)}</Callout.Text>
    </Callout.Root>
  );
}
