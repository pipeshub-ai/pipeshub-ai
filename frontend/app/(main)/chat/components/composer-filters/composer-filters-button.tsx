'use client';

import React, { forwardRef } from 'react';
import { useTranslation } from 'react-i18next';
import { Badge, Flex, IconButton } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { composerFilterCount } from '@/chat/stores/composer-filters-store';
import { useComposerFilters } from './use-composer-filters';

export interface ComposerFiltersButtonProps extends React.ComponentPropsWithoutRef<typeof IconButton> {
  iconColor: string;
  active?: boolean;
}

/** The toolbar's Filters control (its tooltip comes from `ComposerFiltersPopover`): `tune` and, once set, how many filters hold a value. */
export const ComposerFiltersButton = forwardRef<HTMLButtonElement, ComposerFiltersButtonProps>(
  function ComposerFiltersButton({ iconColor, active, style, ...rest }, ref) {
    const { t } = useTranslation();
    const { filters } = useComposerFilters();
    const count = composerFilterCount(filters);
    const label = count
      ? t('chat.composerFilters.buttonWithCount', { count })
      : t('chat.composerFilters.button');
    return (
        <IconButton
          ref={ref}
          type="button"
          className="touch-size"
          variant="ghost"
          color="gray"
          size="2"
          aria-label={label}
          data-testid="composer-filters-button"
          {...rest}
          style={{
            cursor: 'pointer',
            width: 'auto',
            paddingInline: 'var(--space-1)',
            backgroundColor: active ? 'var(--olive-3)' : undefined,
            ...style,
          }}
        >
          <Flex align="center" gap="1">
            <MaterialIcon name="tune" size={16} color={iconColor} />
            {count > 0 && (
              <Badge size="1" variant="soft" radius="full" aria-hidden>
                {count}
              </Badge>
            )}
          </Flex>
        </IconButton>
    );
  },
);
