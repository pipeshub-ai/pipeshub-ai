'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from '@radix-ui/themes';
import { Notice } from '@/app/components/ui/notice';
import type { VectorDbMemoryReport } from './api';

export type { VectorDbMemoryReport };

export const VECTOR_DB_SIZING_GUIDE_URL =
  'https://github.com/pipeshub-ai/pipeshub-ai/blob/main/docs/deployment/vector-db-sizing.md';

const GIB = 1024 ** 3;

/**
 * The server decides the threshold; the page only shows its verdict, and only
 * when both figures it quotes are present.
 */
export function shouldWarnAboutVectorDbMemory(
  report: VectorDbMemoryReport | null | undefined,
): report is VectorDbMemoryReport & { neededBytes: number; availableBytes: number } {
  return (
    report?.status === 'insufficient' &&
    typeof report.neededBytes === 'number' &&
    typeof report.availableBytes === 'number'
  );
}

/** The index fits, but part of what every search reads sits on disk: a layout warning, with no figures to quote. */
export function isVectorDbLayoutCold(report: VectorDbMemoryReport | null | undefined): boolean {
  return report?.status === 'layout_cold';
}

export function formatGigabytes(bytes: number, locale: string): string {
  return new Intl.NumberFormat(locale, { maximumFractionDigits: 1, minimumFractionDigits: 1 }).format(
    bytes / GIB,
  );
}

export function VectorDbMemoryWarning({ report }: { report: VectorDbMemoryReport | null }) {
  const { t, i18n } = useTranslation();
  let title: string;
  let message: string;
  if (shouldWarnAboutVectorDbMemory(report)) {
    const values = {
      needed: formatGigabytes(report.neededBytes, i18n.language),
      available: formatGigabytes(report.availableBytes, i18n.language),
    };
    title = t('workspace.services.vectorDbMemory.title');
    message =
      report.availableSource === 'host'
        ? t('workspace.services.vectorDbMemory.messageHost', values)
        : t('workspace.services.vectorDbMemory.message', values);
  } else if (isVectorDbLayoutCold(report)) {
    title = t('workspace.services.vectorDbMemory.layoutColdTitle');
    message = t('workspace.services.vectorDbMemory.layoutColdMessage');
  } else {
    return null;
  }

  return (
    <Notice role="alert" tone="warning" title={title}>
      <div>{message}</div>
      <Link href={VECTOR_DB_SIZING_GUIDE_URL} target="_blank" rel="noopener noreferrer">
        {t('workspace.services.vectorDbMemory.guide')}
      </Link>
    </Notice>
  );
}
