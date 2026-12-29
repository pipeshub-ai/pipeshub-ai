'use client';

import React, { createContext, useContext } from 'react';
import { IconButton } from '@/app/components/ui/icon-button';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';

interface ShareButtonProps {
  onClick: () => void;
}

/**
 * How Share draws itself: `text` (a glyph and "Share", as in a page header) or `icon` (a 24px icon button with the
 * name in a tooltip, as in a chat's top bar). A surface that holds a share group sets it for everything inside.
 */
export const ShareButtonAppearance = createContext<'text' | 'icon'>('text');

export function ShareButton({ onClick }: ShareButtonProps) {
  const { t } = useTranslation();
  const appearance = useContext(ShareButtonAppearance);

  if (appearance === 'icon') {
    return (
      <IconButton
        icon="ios_share"
        aria-label={t('action.share')}
        tooltip
        onClick={onClick}
        className="ghost-box touch-size"
      />
    );
  }

  return (
    <Button intent="quiet" size="sm" icon="ios_share" onClick={onClick}>
      {t('action.share')}
    </Button>
  );
}
