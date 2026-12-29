'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Notice } from '@/app/components/ui/notice';

const MAX_WARNINGS = 5;

/**
 * The API reports configuration that works but loses data or misbehaves as plain
 * strings next to a healthy status. Anything that is not a non-empty string is dropped.
 */
export function readHealthWarnings(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  return raw
    .filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
    .slice(0, MAX_WARNINGS);
}

export function HealthWarnings({ warnings }: { warnings: string[] }) {
  const { t } = useTranslation();
  if (warnings.length === 0) return null;

  return (
    // A standing advisory, not an event that needs interrupting: announced politely.
    <Notice role="status" tone="warning" title={t('workspace.services.healthWarnings.title')} data-testid="health-warnings">
      {warnings.map((warning) => (
        <div key={warning}>{warning}</div>
      ))}
    </Notice>
  );
}
