'use client';

import React, { useId } from 'react';
import { Flex, Text, TextField } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { IconButton } from '@/app/components/ui/icon-button';

const MAX_REDIRECT_URIS = 10;

/** The addresses a sign-in may return to; there is always one row. */
export function RedirectUrisField({
  uris,
  onChange,
  onBlur,
  error,
}: {
  uris: string[];
  onChange: (next: string[]) => void;
  onBlur?: () => void;
  error?: string;
}) {
  const { t } = useTranslation();
  const errorId = `${useId()}-error`;
  return (
    <Card surface="subtle">
      <Flex direction="column" gap="1">
        <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
          {t('workspace.oauth2.create.redirectHeading')}
          <Text as="span" weight="medium" style={{ color: 'var(--red-a11)', marginLeft: 2 }} aria-hidden>
            *
          </Text>
        </Text>
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {t('workspace.oauth2.create.redirectHelper')}
        </Text>
        {error && (
          <Text id={errorId} role="alert" size="1" style={{ color: 'var(--red-a11)' }}>
            {error}
          </Text>
        )}
      </Flex>
      <Flex direction="column" gap="2" mt="3">
        {uris.map((uri, index) => (
          <Flex key={index} align="center" gap="2">
            <TextField.Root
              size="2"
              color={error ? 'red' : undefined}
              aria-invalid={error ? true : undefined}
              aria-describedby={error ? errorId : undefined}
              aria-label={t('workspace.oauth2.create.redirectHeading')}
              onBlur={onBlur}
              placeholder={t('workspace.oauth2.create.redirectPlaceholder')}
              value={uri}
              onChange={(e) => onChange(uris.map((u, i) => (i === index ? e.target.value : u)))}
              style={{ flex: 1, minWidth: 0 }}
            />
            <IconButton
              size="md"
              type="button"
              icon="close"
              disabled={uris.length <= 1}
              aria-label={t('workspace.oauth2.create.removeRedirectAria')}
              onClick={() => onChange(uris.filter((_, i) => i !== index))}
            />
          </Flex>
        ))}
      </Flex>
      {uris.length >= MAX_REDIRECT_URIS ? (
        <Text as="p" size="1" mt="2" style={{ color: 'var(--amber-11)' }}>
          {t('workspace.oauth2.create.redirectUriLimitNote')}
        </Text>
      ) : (
        <Button intent="link" type="button" icon="add" mt="2" onClick={() => onChange([...uris, ''])}>
          {t('workspace.oauth2.create.addRedirectUri')}
        </Button>
      )}
    </Card>
  );
}
