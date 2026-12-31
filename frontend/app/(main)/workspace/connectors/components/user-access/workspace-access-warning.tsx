'use client';

import React, { useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { Callout, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

const KEY = 'workspace.connectors.fields.notion.accessMode';

/** What opening synced pages to the workspace's members means. `reveal`: scroll it into view when it appears. */
export function WorkspaceAccessWarning({ reveal = false }: { reveal?: boolean }) {
  const { t } = useTranslation();
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (reveal) ref.current?.scrollIntoView?.({ block: 'nearest' });
  }, [reveal]);

  return (
    <Callout.Root ref={ref} color="red" size="1" role="alert">
      <Callout.Icon>
        <MaterialIcon name="warning" size={16} />
      </Callout.Icon>
      <Callout.Text>{t(`${KEY}.warning`)}</Callout.Text>
    </Callout.Root>
  );
}

/** The workspace option as a saved value, shown as a warning on the card and in settings. */
export function WorkspaceAccessValue() {
  const { t } = useTranslation();
  return (
    <Text size="2" color="red" weight="medium">
      <MaterialIcon
        name="warning"
        size={14}
        label={t('status.warning')}
        style={{ verticalAlign: 'text-bottom', marginRight: 'var(--space-1)' }}
      />
      {t(`${KEY}.options.workspace`)}
    </Text>
  );
}
