'use client';

import React, { useEffect, useId, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text, TextField } from '@radix-ui/themes';
import { Fold } from '@/app/components/ui/fold';
import { Notice } from '@/app/components/ui/notice';
import { SwitchRow } from '@/app/(main)/workspace/components/settings-row';
import { MAX_IMAGES_PER_PAGE } from '../types';

export const MIN_IMAGES = 1;
export const MAX_IMAGES = MAX_IMAGES_PER_PAGE;

interface SendImagesRowProps {
  enabled: boolean;
  maxImages: number;
  onToggle: (enabled: boolean) => void;
  onMaxImagesCommit: (value: number) => void;
  disabled?: boolean;
}

/** The whole number the server accepts for `maxImages`, or null. */
export function parseMaxImages(text: string): number | null {
  const trimmed = text.trim();
  if (trimmed === '') return null;
  const parsed = Number(trimmed);
  return Number.isInteger(parsed) && parsed >= MIN_IMAGES && parsed <= MAX_IMAGES ? parsed : null;
}

export function SendImagesRow({
  enabled,
  maxImages,
  onToggle,
  onMaxImagesCommit,
  disabled = false,
}: SendImagesRowProps) {
  const { t } = useTranslation();
  const [inputValue, setInputValue] = useState(String(maxImages));
  const [invalid, setInvalid] = useState(false);
  const helpId = useId();

  useEffect(() => {
    setInputValue(String(maxImages));
    setInvalid(false);
  }, [maxImages]);

  const handleCommit = () => {
    const parsed = parseMaxImages(inputValue);
    if (parsed === null) {
      setInvalid(true);
      setInputValue(String(maxImages));
      return;
    }
    setInvalid(false);
    if (parsed !== maxImages) onMaxImagesCommit(parsed);
  };

  return (
    <>
      <SwitchRow
        label={t('workspace.webSearch.sendImages')}
        description={t('workspace.webSearch.sendImagesDescription')}
        checked={enabled}
        disabled={disabled}
        onChange={onToggle}
      />

      <Fold open={enabled}>
        <Flex direction="column" gap="2">
          <Text as="label" size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
            {t('workspace.webSearch.maxImages')}
            <TextField.Root
              type="number"
              inputMode="numeric"
              min={MIN_IMAGES}
              max={MAX_IMAGES}
              step={1}
              value={inputValue}
              aria-invalid={invalid}
              aria-describedby={helpId}
              onChange={(e) => setInputValue(e.target.value)}
              onBlur={handleCommit}
              onKeyDown={(e) => {
                if (e.key === 'Enter') (e.target as HTMLInputElement).blur();
              }}
              disabled={disabled}
              style={{ maxWidth: 220, marginTop: 'var(--space-2)' }}
            />
          </Text>
          <Text
            id={helpId}
            size="1"
            role={invalid ? 'alert' : undefined}
            style={{ color: invalid ? 'var(--red-11)' : 'var(--text-secondary)' }}
          >
            {invalid ? t('workspace.webSearch.maxImagesInvalid') : t('workspace.webSearch.maxImagesHelp')}
          </Text>
          <Notice tone="warning">{t('workspace.webSearch.imagesCostWarning')}</Notice>
        </Flex>
      </Fold>
    </>
  );
}
