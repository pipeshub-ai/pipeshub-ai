'use client';

import type { ReactNode } from 'react';
import { FileIcon } from '@/app/components/ui';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { PinnedItem } from './api';

export const pinnedHref = ({ kind, id }: PinnedItem): string =>
  kind === 'dashboard' ? `/dashboards/?dashboardId=${encodeURIComponent(id)}` : `/artifacts/?artifactId=${encodeURIComponent(id)}`;

/** A dashboard by its own glyph, a file by its type. */
export function pinnedIcon({ kind, title, mimeType }: PinnedItem): ReactNode {
  return kind === 'dashboard' ? <MaterialIcon name="monitoring" size={16} color="var(--text-secondary)" /> : <FileIcon filename={title} mimeType={mimeType} size={16} />;
}
