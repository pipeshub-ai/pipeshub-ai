'use client';

import React from 'react';
import { IconButton } from './icon-button';
import { Notice, type NoticeProps } from './notice';

interface PageBannerProps extends Omit<NoticeProps, 'action'> {
  /** With a label for the cross: the person can put the banner away. */
  onDismiss?: () => void;
  dismissLabel?: string;
}

/** A notice across the top of every page, edge to edge. */
export function PageBanner({ onDismiss, dismissLabel, ...rest }: PageBannerProps) {
  return (
    <Notice
      role="status"
      {...rest}
      style={{ borderRadius: 0, flexShrink: 0 }}
      action={onDismiss && <IconButton type="button" icon="close" onClick={onDismiss} aria-label={dismissLabel} />}
    />
  );
}
