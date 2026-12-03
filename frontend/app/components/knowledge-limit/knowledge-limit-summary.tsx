'use client';

import React from 'react';
import { Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { limitSize, type KnowledgeLimit } from './knowledge-limit';

/** "Can see: …" for a connected app in a list. A service token's "everything"
 * is its service account's, not the viewer's. */
export function KnowledgeLimitSummary({
  limit,
  forServiceAccount = false,
}: {
  limit?: KnowledgeLimit | null;
  forServiceAccount?: boolean;
}) {
  const { t } = useTranslation();
  const everything = forServiceAccount
    ? t('knowledgeLimit.serviceAccount.canSeeEverything')
    : t('knowledgeLimit.canSeeEverything');
  return (
    <Text size="1" style={{ color: 'var(--slate-11)' }}>
      {limit ? t('knowledgeLimit.canSeeSome', { count: limitSize(limit) }) : everything}
    </Text>
  );
}

/** On the consent screens: what the app's creator let it see, or nothing when it may see everything. */
export function KnowledgeLimitNotice({ appName, limit }: { appName: string; limit?: KnowledgeLimit | null }) {
  const { t } = useTranslation();
  if (!limit) return null;
  return (
    <Text as="p" size="2" color="gray">
      {t('knowledgeLimit.appLimited', { appName, count: limitSize(limit) })}
    </Text>
  );
}
