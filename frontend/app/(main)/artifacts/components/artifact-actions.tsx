'use client';

import { useState } from 'react';
import type { TFunction } from 'i18next';
import { ItemActionMenu } from '@/knowledge-base/components/item-action-menu';
import { usePinAction } from '@/app/components/pins';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { isReport } from '../report/report';
import type { ArtifactListItem } from '../types';

export interface ArtifactActionHandlers {
  onPreview: (item: ArtifactListItem) => void;
  onDownload: (item: ArtifactListItem) => void;
  onOpenChat: (item: ArtifactListItem) => void;
  onShare: (item: ArtifactListItem) => void;
  onDelete: (item: ArtifactListItem) => void;
}

/** One "…" menu per artifact, shared by the list and grid views. */
export function ArtifactActionMenu({
  item,
  handlers,
  t,
}: {
  item: ArtifactListItem;
  handlers: ArtifactActionHandlers;
  t: TFunction;
}) {
  const isMobile = useIsMobile();
  const pin = usePinAction({ kind: 'artifact', id: item.artifactId, title: item.name, mimeType: item.mimeType ?? undefined });
  // Whether there are pins at all may be known only after the menu was opened: what is under the pointer then stays there.
  const [menu, setMenu] = useState({ open: false, withPin: false });
  return (
    <ItemActionMenu
      open={menu.open}
      onOpenChange={(open) => setMenu(({ withPin }) => ({ open, withPin: open ? pin !== false : withPin }))}
      triggerSize={isMobile ? '4' : '1'}
      triggerLabel={t('artifacts.moreActionsFor', { name: item.name })}
      actions={[
        { icon: 'visibility', label: t('artifacts.preview'), onClick: () => handlers.onPreview(item) },
        // The stored file of a report holds ids in place of names: its page is where it is read and printed.
        !isReport(item) && { icon: 'download', label: t('action.download'), onClick: () => handlers.onDownload(item) },
        menu.withPin && pin,
        // A title means the caller can open that chat; without one the link would 404.
        !!item.conversationTitle && {
          icon: 'chat',
          label: t('artifacts.openInChat'),
          onClick: () => handlers.onOpenChat(item),
        },
        item.role === 'OWNER' && {
          icon: 'ios_share',
          label: t('action.share'),
          onClick: () => handlers.onShare(item),
        },
        item.role === 'OWNER' && {
          icon: 'delete',
          label: t('action.delete'),
          color: 'red',
          separatorBefore: true,
          onClick: () => handlers.onDelete(item),
        },
      ]}
    />
  );
}
