'use client';

import React, { createContext, useContext, useId } from 'react';
import { Flex, Box, Switch, Text, TextField } from '@radix-ui/themes';

export interface SettingsRowProps {
  label: string;
  description?: string;
  children: React.ReactNode;
}

const SettingsRowField = createContext<{ 'aria-labelledby': string; 'aria-describedby'?: string } | null>(null);

/**
 * A row's text field, named by the row's label and described by its description: the visible label is the row's
 * text beside the field, not a `<label>` around it (a row also holds switches and buttons).
 */
export function SettingsRowTextField(props: React.ComponentProps<typeof TextField.Root>) {
  const field = useContext(SettingsRowField);
  return <TextField.Root {...field} {...props} />;
}

export function SettingsRow({ label, description, children }: SettingsRowProps) {
  const id = useId();
  const labelId = `${id}-label`;
  const descriptionId = description ? `${id}-description` : undefined;
  return (
    <Flex
      direction={{ initial: 'column', sm: 'row' }}
      align={{ initial: 'stretch', sm: 'center' }}
      justify="between"
      gap={{ initial: '2', sm: '5' }}
      style={{ width: '100%' }}
    >
      {/* Left: label + description */}
      <Box style={{ flex: 1, minWidth: 0 }}>
        <Text id={labelId} size="2" weight="medium" style={{ color: 'var(--text-primary)', display: 'block' }}>
          {label}
        </Text>
        {description && (
          <Text
            id={descriptionId}
            size="1"
            style={{ color: 'var(--text-secondary)', display: 'block', marginTop: 2, textWrap: 'pretty' }}
          >
            {description}
          </Text>
        )}
      </Box>
      {/* Right: input — proportional width matching Figma */}
      <Box width={{ initial: '100%', sm: '38%' }} minWidth={{ initial: '0', sm: '200px' }} style={{ flexShrink: 0 }}>
        <SettingsRowField.Provider value={{ 'aria-labelledby': labelId, 'aria-describedby': descriptionId }}>{children}</SettingsRowField.Provider>
      </Box>
    </Flex>
  );
}

export interface SwitchRowProps {
  label: string;
  description?: React.ReactNode;
  /** Beside the label, e.g. a state badge. */
  badge?: React.ReactNode;
  /** Before the switch, e.g. a reset link. */
  actions?: React.ReactNode;
  checked: boolean;
  disabled?: boolean;
  onChange: (checked: boolean) => void;
  'data-testid'?: string;
}

/** A setting that is on or off. The words are the switch's own label, so a press on them turns it. */
export function SwitchRow({ label, description, badge, actions, checked, disabled, onChange, ...rest }: SwitchRowProps) {
  const id = useId();
  return (
    <Flex align="center" justify="between" gap="4" width="100%">
      <Box style={{ flex: 1, minWidth: 0 }}>
        <Flex align="center" gap="2" wrap="wrap">
          <Text
            as="label"
            htmlFor={id}
            size="2"
            weight="medium"
            style={{ color: 'var(--text-primary)', cursor: disabled ? undefined : 'pointer' }}
          >
            {label}
          </Text>
          {badge}
        </Flex>
        {description && (
          <Text
            as="div"
            id={`${id}-description`}
            size="1"
            style={{ color: 'var(--text-secondary)', marginTop: 2, textWrap: 'pretty' }}
          >
            {description}
          </Text>
        )}
      </Box>
      {actions}
      <Switch
        {...rest}
        id={id}
        aria-describedby={description ? `${id}-description` : undefined}
        checked={checked}
        disabled={disabled}
        onCheckedChange={onChange}
      />
    </Flex>
  );
}
