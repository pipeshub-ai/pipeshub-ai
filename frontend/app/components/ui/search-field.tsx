'use client';

import React, { useImperativeHandle, useRef } from 'react';
import { TextField } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from './MaterialIcon';
import { IconButton } from './icon-button';
import { Spinner } from './spinner';
import { CONTROL_SIZES, type ControlSize } from './design-config';

export interface SearchFieldProps
  extends Omit<React.ComponentPropsWithoutRef<typeof TextField.Root>, 'value' | 'onChange' | 'size' | 'variant' | 'color' | 'radius' | 'type' | 'children'> {
  value: string;
  onChange: (value: string) => void;
  /** Also the field's accessible name unless `aria-label` is given. */
  placeholder: string;
  /** Default: `md`. */
  size?: ControlSize;
  /** Results are on their way: the magnifier becomes a spinner. */
  loading?: boolean;
}

/** The one search box: magnifier, clear button, Escape clears. */
export const SearchField = React.forwardRef<HTMLInputElement, SearchFieldProps>(function SearchField(
  { value, onChange, placeholder, size = 'md', loading = false, onKeyDown, disabled, ...rest },
  ref,
) {
  const { t } = useTranslation();
  const input = useRef<HTMLInputElement>(null);
  useImperativeHandle(ref, () => input.current as HTMLInputElement);
  const { radix } = CONTROL_SIZES[size];

  const clear = () => {
    onChange('');
    input.current?.focus();
  };

  return (
    <TextField.Root
      ref={input}
      aria-label={placeholder}
      {...rest}
      size={radix}
      type="text"
      value={value}
      placeholder={placeholder}
      disabled={disabled}
      onChange={(e) => onChange(e.target.value)}
      onKeyDown={(e) => {
        // The first Escape clears; the next one reaches the dialog or panel the field is in.
        if (e.key === 'Escape' && value) {
          e.preventDefault();
          e.stopPropagation();
          clear();
        }
        onKeyDown?.(e);
      }}
    >
      <TextField.Slot>
        <span className="search-mark" aria-hidden="true">
          {loading ? <Spinner size={14} /> : <MaterialIcon name="search" size={16} color="var(--text-secondary)" />}
        </span>
      </TextField.Slot>
      {value && !disabled && (
        <TextField.Slot>
          <IconButton className="search-clear" aria-label={t('common.clearSearch')} icon="close" onClick={clear} />
        </TextField.Slot>
      )}
    </TextField.Root>
  );
});
