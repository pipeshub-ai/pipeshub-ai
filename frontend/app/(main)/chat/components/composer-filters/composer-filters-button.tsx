'use client';

import React, { forwardRef } from 'react';
import { useTranslation } from 'react-i18next';
import { Box } from '@radix-ui/themes';
import { IconButton, type IconButtonProps } from '@/app/components/ui/icon-button';
import { Badge } from '@/app/components/ui/badge';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useComposerFilterCount } from './use-composer-filters';

/**
 * The toolbar's Filters control (its tooltip comes from `ComposerFiltersPopover`): `tune`, and once something is chosen a
 * badge with how many values are chosen. The badge sits on the icon's corner, so the button never changes width.
 */
export const ComposerFiltersButton = forwardRef<HTMLButtonElement, Partial<IconButtonProps>>(
  function ComposerFiltersButton({ active, ...rest }, ref) {
    const { t } = useTranslation();
    const count = useComposerFilterCount();
    const label = count
      ? t('chat.composerFilters.buttonWithCount', { count })
      : t('chat.composerFilters.button');
    return (
        <IconButton
          size="md"
          ref={ref}
          type="button"
          className="touch-size"
          aria-label={label}
          data-testid="composer-filters-button"
          intent={active ? 'accent' : 'quiet'}
          {...rest}
        >
          <Box position="relative" style={{ display: 'inline-flex' }}>
            <MaterialIcon name="tune" size={18} />
            {count > 0 && (
              <Badge
                tone="accent"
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
