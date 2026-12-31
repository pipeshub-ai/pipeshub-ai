'use client';

import Link from 'next/link';
import { Flex } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { selectDashboardsEnabled, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';

/** The two views of All artifacts, as links. Files alone need no choice, so nothing shows while dashboards are off. */
export function LibraryViews({ current }: { current: 'files' | 'dashboards' }) {
  const { t } = useTranslation();
  const enabled = useFeatureFlagsStore(selectDashboardsEnabled);
  if (!enabled) return null;
  const views = [
    { key: 'files', href: '/artifacts/', label: t('dashboards.files') },
    { key: 'dashboards', href: '/dashboards/', label: t('dashboards.title') },
  ];
  return (
    <nav aria-label={t('dashboards.views')} style={{ flexShrink: 0, borderBottom: '1px solid var(--border-subtle)' }}>
      <Flex gap="4" px="4">
        {views.map((view) => {
          const selected = view.key === current;
          return (
            <Link
              key={view.key}
              href={view.href}
              className="touch-size"
              aria-current={selected ? 'page' : undefined}
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                height: 36,
                fontSize: 'var(--font-size-2)',
                fontWeight: selected ? 'var(--font-weight-medium)' : 'var(--font-weight-regular)',
                color: selected ? 'var(--text-primary)' : 'var(--text-secondary)',
                textDecoration: 'none',
                boxShadow: selected ? 'inset 0 -2px 0 var(--accent-9)' : undefined,
              }}
            >
              {view.label}
            </Link>
          );
        })}
      </Flex>
    </nav>
  );
}
