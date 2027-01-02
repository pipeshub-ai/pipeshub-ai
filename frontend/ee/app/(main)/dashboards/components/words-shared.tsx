// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

'use client';

import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import type { OwnDashboard } from '@/app/(main)/dashboards/types';
import { Sentence } from '@/app/(main)/dashboards/components/sentence';

/** Every word somebody gets when this dashboard is shared with them: titles, texts, and what each tile counts. Shown before it is. */
export function WordsShared({ dashboard }: { dashboard: OwnDashboard }) {
  const { t } = useTranslation();
  const said = new Map(dashboard.description?.tiles.map((tile) => [tile.tile, tile.sentence ?? []]));
  return (
    <details open style={{ marginTop: 'var(--space-3)' }}>
      <summary className="touch-size" style={{ cursor: 'pointer', color: 'var(--text-primary)', fontSize: 'var(--font-size-2)' }}>
        {t('dashboards.share.words')}
      </summary>
      <Flex direction="column" gap="2" mt="2" style={{ maxHeight: 220, overflowY: 'auto' }} tabIndex={0} role="group" aria-label={t('dashboards.share.words')}>
        <Text size="2" weight="medium" dir="auto" style={{ color: 'var(--text-primary)', overflowWrap: 'anywhere' }}>{dashboard.definition?.title}</Text>
        {dashboard.definition?.tiles.map((tile) => (
          <div key={tile.id}>
            <Text as="p" size="1" weight="medium" dir="auto" style={{ margin: 0, color: 'var(--text-primary)', overflowWrap: 'anywhere' }}>
              {tile.title ?? t('dashboards.tile.untitled')}
            </Text>
            {tile.text ? (
              <Text as="p" size="1" dir="auto" style={{ margin: 0, color: 'var(--text-secondary)', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{tile.text}</Text>
            ) : null}
            {said.get(tile.id)?.length ? <Sentence parts={said.get(tile.id)!} /> : null}
          </div>
        ))}
      </Flex>
    </details>
  );
}
