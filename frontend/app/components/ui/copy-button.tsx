'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { useCopyText } from '@/lib/hooks/use-copy-text';
import { IconButton, type IconButtonProps } from './icon-button';
import { IconSwap } from './icon-swap';
import { CONTROL_SIZES } from './design-config';

export interface CopyButtonProps extends Omit<IconButtonProps, 'aria-label' | 'icon' | 'onClick' | 'loading' | 'children'> {
  text: string;
  /** What is copied, such as "Copy link". Default: "Copy". */
  label?: string;
  /** Runs after the text is on the clipboard, or with `false` when the browser refused. */
  onCopied?: (ok: boolean) => void;
}

/** Copies text; the icon turns into a tick for two seconds. */
export function CopyButton({ text, label, onCopied, size = 'sm', ...rest }: CopyButtonProps) {
  const { t } = useTranslation();
  const { copied, copy } = useCopyText();
  const name = copied ? t('common.copied') : (label ?? t('common.copy'));
  return (
    <IconButton
      {...rest}
      size={size}
      aria-label={name}
      onClick={(event) => {
        event.stopPropagation();
        void copy(text).then(onCopied);
      }}
    >
      <IconSwap from="content_copy" to="check" swapped={copied} size={CONTROL_SIZES[size].icon} />
    </IconButton>
  );
}
