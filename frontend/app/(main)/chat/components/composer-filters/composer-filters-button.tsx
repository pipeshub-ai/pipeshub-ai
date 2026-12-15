'use client';

import React, { forwardRef } from 'react';
import { useTranslation } from 'react-i18next';
import { Badge, Box, IconButton } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useComposerFilterCount } from './use-composer-filters';

export interface ComposerFiltersButtonProps extends React.ComponentPropsWithoutRef<typeof IconButton> {
  iconColor: string;
  active?: boolean;
}

/**
 * The toolbar's Filters control (its tooltip comes from `ComposerFiltersPopover`): `tune`, and once something is chosen a
 * badge with how many values are chosen. The badge sits on the icon's corner, so the button never changes width.
 */
export const ComposerFiltersButton = forwardRef<HTMLButtonElement, ComposerFiltersButtonProps>(
  function ComposerFiltersButton({ iconColor, active, style, ...rest }, ref) {
    const { t } = useTranslation();
    const count = useComposerFilterCount();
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
            backgroundColor: active ? 'var(--olive-3)' : undefined,
            ...style,
          }}
        >
          <Box position="relative" style={{ display: 'inline-flex' }}>
            <MaterialIcon name="tune" size={16} color={iconColor} />
            {count > 0 && (
              <Badge
                size="1"
                variant="soft"
                radius="full"
                aria-hidden
                data-testid="composer-filters-badge"
                style={{
                  position: 'absolute',
                  top: 'calc(var(--space-2) * -1)',
                  insetInlineEnd: 'calc(var(--space-2) * -1)',
                  minWidth: 'var(--space-4)',
                  justifyContent: 'center',
                  paddingInline: 'var(--space-1)',
                  pointerEvents: 'none',
                }}
              >
                {count}
              </Badge>
            )}
          </Box>
        </IconButton>
    );
  },
);
