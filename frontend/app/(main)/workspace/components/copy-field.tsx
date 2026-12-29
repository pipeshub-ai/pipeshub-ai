'use client';

import React, { useState } from 'react';
import { Flex } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { CopyButton } from '@/app/components/ui/copy-button';
import { IconButton } from '@/app/components/ui/icon-button';
import { SecretTextField } from '@/app/components/ui/secret-text-field';
import { useToastStore } from '@/lib/store/toast-store';

/** Says that the browser refused to copy; a success already shows in the button. */
export function useCopyFailedToast(): (ok: boolean) => void {
  const { t } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  return (ok) => {
    if (ok) return;
    addToast({ variant: 'error', title: t('workspace.oauth2.manageApplication.copyErrorTitle'), duration: 4000 });
  };
}

export interface CopyFieldProps {
  id?: string;
  value: string;
  copyLabel: string;
  /** Names the field when no label element points at `id`. */
  'aria-label'?: string;
  /** Hides the value behind dots until the eye button is pressed. */
  reveal?: { showLabel: string; hideLabel: string };
}

/** A value to read and copy: a client ID, an address, or a secret shown once. */
export function CopyField({ id, value, copyLabel, 'aria-label': ariaLabel, reveal }: CopyFieldProps) {
  const [shown, setShown] = useState(false);
  const onCopied = useCopyFailedToast();
  return (
    <Flex align="center" gap="2" width="100%">
      <SecretTextField
        {...(id ? { id } : {})}
        size="2"
        readOnly
        masked={!!reveal && !shown}
        value={value}
        aria-label={ariaLabel}
        style={{ flex: 1, minWidth: 0, fontFamily: 'var(--code-font-family)' }}
      />
      {reveal && (
        <IconButton
          intent="secondary"
          size="md"
          type="button"
          icon={shown ? 'visibility_off' : 'visibility'}
          aria-label={shown ? reveal.hideLabel : reveal.showLabel}
          onClick={() => setShown((v) => !v)}
        />
      )}
      <CopyButton intent="secondary" size="md" type="button" text={value} label={copyLabel} onCopied={onCopied} />
    </Flex>
  );
}
