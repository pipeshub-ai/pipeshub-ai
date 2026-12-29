'use client';

import React, { useRef, useEffect } from 'react';
import { Box, Flex, Text } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { SearchField } from '@/app/components/ui/search-field';
import { useTranslation } from 'react-i18next';

interface SearchBarProps {
  value: string;
  onChange: (value: string) => void;
  onClose: () => void;
  placeholder?: string;
  /** The server searches from this many characters on; the bar says so below that. */
  minLength?: number;
}

/** The search row under a page header, opened by Find. Escape or its button closes it. */
export function SearchBar({ value, onChange, onClose, placeholder, minLength = 0 }: SearchBarProps) {
  const { t } = useTranslation();
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    inputRef.current?.focus();
  }, []);

  const tooShort = value.length > 0 && value.length < minLength;

  return (
    <Box
      className="enter-fade"
      style={{ padding: 'var(--space-2) var(--space-3)', borderBottom: '1px solid var(--border-subtle)', flexShrink: 0 }}
    >
      <Flex align="center" gap="2">
        <Box style={{ flex: 1, minWidth: 0 }}>
          <SearchField
            ref={inputRef}
            value={value}
            onChange={onChange}
            placeholder={placeholder || t('kb.searchPlaceholder')}
            aria-invalid={tooShort || undefined}
            onKeyDown={(e) => {
              if (e.key === 'Escape') onClose();
            }}
          />
        </Box>
        <IconButton size="md" icon="close" aria-label={t('artifacts.closeSearch')} onClick={onClose} />
      </Flex>
      {tooShort && (
        <Text as="p" size="1" color="red" role="status" mt="1">
          {t('kb.searchMinChars')}
        </Text>
      )}
    </Box>
  );
}
